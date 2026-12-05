from fastapi import Depends, APIRouter, BackgroundTasks, HTTPException
from backend.src.core.auth import get_current_user, verify_user_ownership
from pydantic import BaseModel
import logging

from backend.src.core.browser_manager import BrowserManager
from backend.src.modules.extractor.service import executar_extracao, executar_extracao_url
from backend.src.modules.extractor.scheduler import autopilot_scheduler
from backend.src.modules.opportunities.repository import ProfileRepository

repo_profile = ProfileRepository()

router = APIRouter()
logger = logging.getLogger(__name__)

class ExtractorRequest(BaseModel):
    user_id: str

class UrlExtractorRequest(BaseModel):
    user_id: str
    url: str

# Mantido por compatibilidade com outros módulos (ex: auth/privacy)
active_autopilots = autopilot_scheduler.active_autopilots

def manage_autopilot(user_id: str):
    return autopilot_scheduler.check_user(user_id)

from backend.src.modules.extractor.repository import ActivityRepository

repo_activity = ActivityRepository()

@router.get("/api/extractor/activities/latest")
def get_latest_activity(user_id: str, current_user: dict = Depends(get_current_user)):
    if user_id != current_user['user_id']: raise HTTPException(status_code=403, detail="Acesso negado")
    return repo_activity.get_latest_activity(user_id)

@router.get("/api/extractor/activities")
def get_activities(user_id: str, limit: int = 50, current_user: dict = Depends(get_current_user)):
    if user_id != current_user['user_id']: raise HTTPException(status_code=403, detail="Acesso negado")
    return repo_activity.get_activities(user_id, limit=limit)

@router.post("/api/extractor/run")
def trigger_extraction(req: ExtractorRequest, background_tasks: BackgroundTasks, current_user: dict = Depends(get_current_user)):
    from fastapi import HTTPException
    from backend.src.core.llm_client import _get_active_llm, get_user_key, PROVIDER_NAMES
    from backend.src.core.activity_logger import AgentActivityLogger
    if req.user_id != current_user['user_id']: raise HTTPException(status_code=403)
    scout_llm = _get_active_llm(req.user_id, "scout")
    if not get_user_key(req.user_id, scout_llm):
        prov_label = PROVIDER_NAMES.get(scout_llm, scout_llm.upper())
        msg = f"Chave de API para {prov_label} não configurada em memória. Acesse Configurações -> Motores e Provedores de I.A para informar sua API Key."
        AgentActivityLogger.log(req.user_id, "Scout", msg, "alerta", 1)
        raise HTTPException(status_code=400, detail=msg)
    BrowserManager.clear_cancelled(req.user_id)
    background_tasks.add_task(executar_extracao, req.user_id, True)
    return {"mensagem": "Extrator disparado! Ele varrerá a web em segundo plano."}

@router.post("/api/extractor/run-url")
def trigger_url_extraction(req: UrlExtractorRequest, background_tasks: BackgroundTasks, current_user: dict = Depends(get_current_user)):
    from fastapi import HTTPException
    from backend.src.core.llm_client import _get_active_llm, get_user_key, PROVIDER_NAMES
    from backend.src.core.activity_logger import AgentActivityLogger
    if req.user_id != current_user['user_id']: raise HTTPException(status_code=403)
    scout_llm = _get_active_llm(req.user_id, "scout")
    if not get_user_key(req.user_id, scout_llm):
        prov_label = PROVIDER_NAMES.get(scout_llm, scout_llm.upper())
        msg = f"Chave de API para {prov_label} não configurada em memória. Acesse Configurações -> Motores e Provedores de I.A para informar sua API Key."
        AgentActivityLogger.log(req.user_id, "Scout", msg, "alerta", 1)
        raise HTTPException(status_code=400, detail=msg)
    BrowserManager.clear_cancelled(req.user_id)
    background_tasks.add_task(executar_extracao_url, req.user_id, req.url)
    return {"mensagem": "Extração de URL iniciada! Ela será processada em background."}

@router.post("/api/autopilot/check")
async def check_autopilot(req: ExtractorRequest, current_user: dict = Depends(get_current_user)):
    if req.user_id != current_user['user_id']:
        raise HTTPException(status_code=403, detail="Acesso negado")
    result = manage_autopilot(req.user_id)
    if result.get("status") == "cooldown":
        raise HTTPException(status_code=429, detail=result.get("message"))
    return result

@router.get("/api/autopilot/status")
async def get_autopilot_status(user_id: str, current_user: dict = Depends(get_current_user)):
    if user_id != current_user['user_id']:
        raise HTTPException(status_code=403, detail="Acesso negado")
    return autopilot_scheduler.get_status(user_id)
