import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { supabase } from "@/lib/supabase";
import { api } from "@/core/api";
import { toast } from "sonner";

export interface AutopilotStatusData {
  userId: string;
  autopilot: boolean;
  isRunning: boolean;
  intervalHours: number;
  intervalSeconds: number;
  nextRunAt: string | null;
  secondsRemaining: number | null;
  cooldownRemainingSeconds: number;
  syncedAt: number;
}

export function useAutopilotStatus() {
  return useQuery<AutopilotStatusData>({
    queryKey: ["autopilot"],
    queryFn: async () => {
      const { data: { user } } = await supabase.auth.getUser();
      if (!user) throw new Error("Usuário não autenticado");

      try {
        const res = await api.get(`/api/autopilot/status?user_id=${user.id}`);
        const srv = res.data;
        return {
          userId: user.id,
          autopilot: Boolean(srv?.active),
          isRunning: Boolean(srv?.is_running),
          intervalHours: srv?.interval_hours ?? 3,
          intervalSeconds: srv?.interval_seconds ?? 10800,
          nextRunAt: srv?.next_run_at ?? null,
          secondsRemaining: typeof srv?.seconds_remaining === "number" ? srv.seconds_remaining : null,
          cooldownRemainingSeconds: srv?.cooldown_remaining_seconds ?? 0,
          syncedAt: Date.now(),
        };
      } catch {
        const { data } = await supabase
          .from("configuracoes_usuario")
          .select("piloto_automatico_ativado, interval_hours")
          .eq("perfil_id", user.id)
          .single();

        const intervalHours = data?.interval_hours || 3;
        return {
          userId: user.id,
          autopilot: data?.piloto_automatico_ativado || false,
          isRunning: false,
          intervalHours,
          intervalSeconds: Math.round(intervalHours * 3600),
          nextRunAt: null,
          secondsRemaining: null,
          cooldownRemainingSeconds: 0,
          syncedAt: Date.now(),
        };
      }
    },
    refetchInterval: 15000,
  });
}

export function useToggleAutopilot() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: async ({ userId, newState }: { userId: string; newState: boolean }) => {
      const { error } = await supabase
        .from("configuracoes_usuario")
        .update({ piloto_automatico_ativado: newState })
        .eq("perfil_id", userId);
      
      if (error) throw error;
      
      try {
        // Notifica o backend Python para iniciar/encerrar o cron do usuário
        const res = await api.post('/api/autopilot/check', { user_id: userId });

        // Proativamente aciona a ilha dinâmica no frontend para melhor feedback visual
        if (newState) {
          window.dispatchEvent(new CustomEvent('motor-started'));
        }

        return {
          newState,
          cooldownRemainingSeconds: res.data?.cooldown_remaining_seconds ?? (newState ? 0 : 3),
        };
      } catch (err: any) {
        // Reverte flag no banco se o backend recusou (ex: cooldown 429)
        await supabase
          .from("configuracoes_usuario")
          .update({ piloto_automatico_ativado: !newState })
          .eq("perfil_id", userId);
        throw err;
      }
    },
    onSuccess: ({ newState }) => {
      toast.success(newState ? "Motor Iniciado! O piloto automático vai orquestrar a equipe." : "Motor Desligado. Encerrando tarefas pendentes. Operação manual.");
      queryClient.invalidateQueries({ queryKey: ["autopilot"] });
    },
    onError: (err: any) => {
      const detail = err?.response?.data?.detail || "Erro ao alterar piloto automático";
      toast.error(detail);
      queryClient.invalidateQueries({ queryKey: ["autopilot"] });
    }
  });
}

export async function getLatestAgentActivity(userId: string) {
  try {
    const res = await api.get(`/api/extractor/activities/latest?user_id=${userId}`);
    return res.data;
  } catch (error) {
    console.error("Erro ao buscar última atividade do agente:", error);
    return null;
  }
}

export function useAgentActivities(userId?: string, limit: number = 50) {
  return useQuery({
    queryKey: ["agent-activities", userId, limit],
    queryFn: async () => {
      let uid = userId;
      if (!uid) {
        const { data: { user } } = await supabase.auth.getUser();
        if (!user) throw new Error("Usuário não autenticado");
        uid = user.id;
      }
      const res = await api.get(`/api/extractor/activities?user_id=${uid}&limit=${limit}`);
      return res.data;
    },
    enabled: !!userId,
  });
}
