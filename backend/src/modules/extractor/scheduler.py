import asyncio
import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, Optional, Set

from backend.src.core.activity_logger import AgentActivityLogger
from backend.src.core.browser_manager import BrowserManager
from backend.src.modules.extractor.service import executar_extracao
from backend.src.modules.opportunities.repository import ProfileRepository

logger = logging.getLogger(__name__)


@dataclass
class AutopilotUserState:
    user_id: str
    active: bool = False
    interval_hours: float = 3.0
    interval_seconds: int = 10800
    next_run_at: Optional[float] = None
    is_running: bool = False
    current_task: Optional[asyncio.Task] = None
    cooldown_until: float = 0.0
    last_run_started_at: Optional[float] = None
    last_run_finished_at: Optional[float] = None


class AutopilotScheduler:
    """
    Orquestrador central (cron job em memória) do Piloto Automático.
    - Mantém estado autoritativo (backend-first) do próximo ciclo por usuário.
    - Dispara ciclos apenas quando `now >= next_run_at`, respeitando `interval_seconds`.
    - Cancela tasks ativas ao desligar e impõe cooldown de 3s para evitar processamento paralelo.
    """

    COOLDOWN_SECONDS: float = 3.0
    TICK_SECONDS: float = 5.0

    def __init__(self, repo_profile: Optional[ProfileRepository] = None):
        self.repo_profile = repo_profile or ProfileRepository()
        self._states: Dict[str, AutopilotUserState] = {}
        self.active_autopilots: Set[str] = set()
        self._cron_task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None

    def _get_or_create_state(self, user_id: str) -> AutopilotUserState:
        if user_id not in self._states:
            self._states[user_id] = AutopilotUserState(user_id=user_id)
        return self._states[user_id]

    @staticmethod
    def _to_interval_seconds(interval_hours: float) -> int:
        try:
            hours = float(interval_hours)
        except (TypeError, ValueError):
            hours = 3.0
        if hours <= 0:
            hours = 3.0
        return max(60, int(round(hours * 3600)))

    @staticmethod
    def _iso_from_ts(ts: Optional[float]) -> Optional[str]:
        if ts is None:
            return None
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()

    def get_cooldown_remaining(self, user_id: str) -> float:
        state = self._states.get(user_id)
        if not state:
            return 0.0
        return max(0.0, state.cooldown_until - time.time())

    def ensure_cron_started(self) -> None:
        """Garante que o loop de cron esteja rodando no event loop ativo."""
        if self._cron_task is not None and not self._cron_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
            self._stop_event = asyncio.Event()
            self._cron_task = loop.create_task(self._cron_loop(), name="autopilot-cron")
            logger.info("Cron do Piloto Automático iniciado no event loop.")
        except RuntimeError:
            # Chamado fora de um event loop ativo (ex: testes síncronos)
            pass

    async def start(self) -> None:
        self.ensure_cron_started()

    async def stop(self) -> None:
        """Encerra graciosamente o cron e quaisquer ciclos em execução (shutdown)."""
        if self._stop_event is not None:
            self._stop_event.set()
        if self._cron_task is not None and not self._cron_task.done():
            self._cron_task.cancel()
            try:
                await self._cron_task
            except asyncio.CancelledError:
                pass
        self._cron_task = None

        for user_id in list(self._states.keys()):
            state = self._states[user_id]
            if state.current_task is not None and not state.current_task.done():
                state.current_task.cancel()
            state.active = False
            state.is_running = False
            state.next_run_at = None
        self.active_autopilots.clear()
        logger.info("Cron do Piloto Automático encerrado.")

    def stop_user(self, user_id: str, apply_cooldown: bool = True, log_activity: bool = True) -> dict:
        state = self._get_or_create_state(user_id)
        was_active = state.active or (user_id in self.active_autopilots) or state.is_running

        state.active = False
        state.next_run_at = None
        state.is_running = False
        self.active_autopilots.discard(user_id)
        BrowserManager.cancel_user(user_id)

        if state.current_task is not None and not state.current_task.done():
            state.current_task.cancel()
        state.current_task = None

        if apply_cooldown:
            state.cooldown_until = time.time() + self.COOLDOWN_SECONDS

        if was_active and log_activity:
            AgentActivityLogger.log(user_id, "Motor", "Piloto automático desligado.", "concluido", 4)

        cooldown_secs = int(math.ceil(self.get_cooldown_remaining(user_id))) if apply_cooldown else 0
        return {
            "status": "stopped" if was_active else "unchanged",
            "message": "Autopilot desativado." if was_active else "Autopilot já estava desativado.",
            "cooldown_remaining_seconds": cooldown_secs,
        }

    def _schedule_coro(self, coro) -> Optional[asyncio.Task]:
        try:
            loop = asyncio.get_running_loop()
            return loop.create_task(coro)
        except RuntimeError:
            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    asyncio.run_coroutine_threadsafe(coro, loop)
                    return None
                return loop.create_task(coro)
            except Exception as e:
                logger.error(f"Erro ao agendar task do Autopilot: {e}")
                coro.close()
                return None

    def _spawn_cycle(self, user_id: str) -> bool:
        state = self._get_or_create_state(user_id)
        if state.is_running or (state.current_task is not None and not state.current_task.done()):
            logger.debug(f"Ciclo do Autopilot já em andamento para {user_id}. Ignorando disparo duplicado.")
            return False

        state.is_running = True
        state.last_run_started_at = time.time()
        state.next_run_at = None
        task = self._schedule_coro(self._run_single_cycle(user_id))
        state.current_task = task
        return True

    async def _run_single_cycle(self, user_id: str) -> None:
        state = self._get_or_create_state(user_id)
        try:
            if not state.active or user_id not in self.active_autopilots or BrowserManager.is_cancelled(user_id):
                return

            conf_res = self.repo_profile.get_user_settings(user_id)
            if not (conf_res and conf_res.get("piloto_automatico_ativado")):
                logger.info(f"Autopilot desativado no banco para {user_id}. Abortando ciclo.")
                self.stop_user(user_id, apply_cooldown=False, log_activity=False)
                return

            # Mantém o intervalo sempre atualizado antes da execução
            interval_hours = float(conf_res.get("interval_hours") or 3)
            state.interval_hours = interval_hours
            state.interval_seconds = self._to_interval_seconds(interval_hours)

            logger.info(f"Iniciando ciclo programado (Autopilot) para {user_id}")
            await asyncio.to_thread(executar_extracao, user_id)
        except asyncio.CancelledError:
            logger.info(f"Ciclo do Autopilot cancelado para {user_id}.")
            raise
        except Exception as e:
            if not BrowserManager.is_cancelled(user_id):
                logger.error(f"Erro no ciclo do Autopilot para {user_id}: {e}", exc_info=True)
        finally:
            now = time.time()
            state.is_running = False
            state.last_run_finished_at = now
            state.current_task = None

            if state.active and user_id in self.active_autopilots and not BrowserManager.is_cancelled(user_id):
                # Reconsulta o intervalo caso o usuário tenha alterado durante a execução
                try:
                    conf_after = self.repo_profile.get_user_settings(user_id)
                    if conf_after and conf_after.get("piloto_automatico_ativado"):
                        hours_after = float(conf_after.get("interval_hours") or state.interval_hours)
                        state.interval_hours = hours_after
                        state.interval_seconds = self._to_interval_seconds(hours_after)
                        state.next_run_at = now + state.interval_seconds
                        logger.debug(
                            f"Próximo ciclo do Autopilot para {user_id} agendado em {state.interval_seconds}s."
                        )
                    else:
                        state.active = False
                        state.next_run_at = None
                        self.active_autopilots.discard(user_id)
                except Exception as e:
                    logger.warning(f"Falha ao reconsultar configurações após ciclo do Autopilot: {e}")
                    state.next_run_at = now + state.interval_seconds
            else:
                state.next_run_at = None

    def check_user(self, user_id: str, from_cron: bool = False) -> dict:
        """
        Sincroniza o estado do Autopilot com o banco de dados.
        Chamado por `POST /api/autopilot/check` e pelo cron job interno.
        """
        self.ensure_cron_started()
        conf = self.repo_profile.get_user_settings(user_id)
        state = self._get_or_create_state(user_id)
        now = time.time()

        if conf and conf.get("piloto_automatico_ativado"):
            interval_hours = float(conf.get("interval_hours") or 3)
            interval_seconds = self._to_interval_seconds(interval_hours)

            if not state.active or user_id not in self.active_autopilots:
                cooldown_rem = self.get_cooldown_remaining(user_id)
                if cooldown_rem > 0:
                    secs = int(math.ceil(cooldown_rem))
                    return {
                        "status": "cooldown",
                        "message": f"Aguarde {secs}s para religar o motor enquanto as tarefas anteriores são encerradas.",
                        "cooldown_remaining_seconds": secs,
                    }

                BrowserManager.clear_cancelled(user_id)
                state.active = True
                state.interval_hours = interval_hours
                state.interval_seconds = interval_seconds
                self.active_autopilots.add(user_id)
                self._spawn_cycle(user_id)

                return {
                    "status": "started",
                    "message": "Autopilot ativado no backend.",
                    "interval_hours": state.interval_hours,
                    "interval_seconds": state.interval_seconds,
                    "is_running": state.is_running,
                    "next_run_at": self._iso_from_ts(state.next_run_at),
                }

            # Já está ativo: verifica se o intervalo foi alterado em Configurações
            if interval_seconds != state.interval_seconds:
                logger.info(
                    f"Intervalo do Autopilot atualizado para {user_id}: "
                    f"{state.interval_seconds}s -> {interval_seconds}s"
                )
                state.interval_hours = interval_hours
                state.interval_seconds = interval_seconds
                if not state.is_running:
                    base_ts = state.last_run_finished_at or now
                    state.next_run_at = max(now, base_ts + interval_seconds)

            # Se disparado pelo cron e o horário chegou, executa novo ciclo
            if from_cron and not state.is_running and state.next_run_at is not None and now >= state.next_run_at:
                self._spawn_cycle(user_id)
                return {
                    "status": "triggered",
                    "message": "Ciclo programado disparado pelo cron.",
                    "is_running": state.is_running,
                }

            return {
                "status": "unchanged",
                "message": "Autopilot já está ativo.",
                "interval_hours": state.interval_hours,
                "interval_seconds": state.interval_seconds,
                "is_running": state.is_running,
                "next_run_at": self._iso_from_ts(state.next_run_at),
            }

        # Desativado no banco
        if state.active or user_id in self.active_autopilots or state.is_running:
            return self.stop_user(user_id, apply_cooldown=True, log_activity=True)

        return {
            "status": "unchanged",
            "cooldown_remaining_seconds": int(math.ceil(self.get_cooldown_remaining(user_id))),
        }

    def tick(self) -> int:
        """Executa uma verificação do cron sobre todos os usuários registrados."""
        now = time.time()
        triggered = 0

        for user_id, state in list(self._states.items()):
            # Se o usuário foi removido de active_autopilots externamente (ex: logout/privacy)
            if state.active and user_id not in self.active_autopilots:
                self.stop_user(user_id, apply_cooldown=False, log_activity=False)
                continue

            if not state.active or state.is_running:
                continue

            if BrowserManager.is_cancelled(user_id):
                self.stop_user(user_id, apply_cooldown=False, log_activity=False)
                continue

            if state.next_run_at is not None and now >= state.next_run_at:
                try:
                    res = self.check_user(user_id, from_cron=True)
                    if res.get("status") == "triggered":
                        triggered += 1
                except Exception as e:
                    logger.error(f"Erro no cron tick do Autopilot para {user_id}: {e}", exc_info=True)

        return triggered

    async def _cron_loop(self) -> None:
        logger.info(f"Loop de cron do Autopilot ativo (tick a cada {self.TICK_SECONDS}s).")
        while self._stop_event is not None and not self._stop_event.is_set():
            try:
                self.tick()
            except Exception as e:
                logger.error(f"Erro inesperado no _cron_loop: {e}", exc_info=True)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.TICK_SECONDS)
            except asyncio.TimeoutError:
                pass

    def get_status(self, user_id: str) -> dict:
        """
        Retorna o estado autoritativo (backend-first) do temporizador para o frontend espelhar.
        """
        now = time.time()
        state = self._states.get(user_id)
        conf = self.repo_profile.get_user_settings(user_id)

        db_active = bool(conf and conf.get("piloto_automatico_ativado"))
        db_interval_hours = float(conf.get("interval_hours") or 3) if conf else 3.0
        db_interval_seconds = self._to_interval_seconds(db_interval_hours)

        cooldown_rem = int(math.ceil(self.get_cooldown_remaining(user_id)))

        if state is None:
            return {
                "active": db_active,
                "is_running": False,
                "interval_hours": db_interval_hours,
                "interval_seconds": db_interval_seconds,
                "next_run_at": None,
                "seconds_remaining": None,
                "cooldown_remaining_seconds": cooldown_rem,
                "server_time": self._iso_from_ts(now),
            }

        # Sincroniza intervalo caso tenha mudado no banco
        if state.active and db_interval_seconds != state.interval_seconds:
            state.interval_hours = db_interval_hours
            state.interval_seconds = db_interval_seconds
            if not state.is_running:
                base_ts = state.last_run_finished_at or now
                state.next_run_at = max(now, base_ts + db_interval_seconds)

        seconds_remaining: Optional[int] = None
        if state.active:
            if state.is_running:
                seconds_remaining = 0
            elif state.next_run_at is not None:
                seconds_remaining = max(0, int(math.ceil(state.next_run_at - now)))

        return {
            "active": state.active,
            "is_running": state.is_running,
            "interval_hours": state.interval_hours,
            "interval_seconds": state.interval_seconds,
            "next_run_at": self._iso_from_ts(state.next_run_at),
            "seconds_remaining": seconds_remaining,
            "cooldown_remaining_seconds": cooldown_rem,
            "server_time": self._iso_from_ts(now),
        }


autopilot_scheduler = AutopilotScheduler()
