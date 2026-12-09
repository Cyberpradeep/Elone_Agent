import type {
  AuditEventRow,
  ChainVerification,
  EvidenceRecord,
  ExecutionPlan,
  IssueSummary,
  MonitorData,
  PlanApprovalsData,
  RequiredTool,
  RunReport,
  ScorecardsData,
  ToolRow,
} from "./types";

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

export function createApi(token: string, fetchImpl: typeof fetch = fetch.bind(globalThis), base = "/api/v1") {
  async function request<T>(method: "GET" | "POST", path: string, body?: unknown): Promise<T> {
    const headers: Record<string, string> = { Authorization: `Bearer ${token}`, Accept: "application/json" };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const response = await fetchImpl(`${base}${path}`, {
      method,
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
    if (!response.ok) {
      let detail = response.statusText || `HTTP ${response.status}`;
      try {
        const parsed = (await response.json()) as { detail?: unknown };
        if (typeof parsed.detail === "string") detail = parsed.detail;
      } catch (err) {
        console.warn("Error body was not JSON", err);
      }
      throw new ApiError(response.status, detail);
    }
    return (await response.json()) as T;
  }

  const id = encodeURIComponent;
  return {
    listIssues: () => request<IssueSummary[]>("GET", "/issues"),
    tools: () => request<ToolRow[]>("GET", "/tools"),
    requiredTools: (issueId: string) => request<RequiredTool[]>("GET", `/tools/required/${id(issueId)}`),
    auditEvents: (issueId: string) => request<AuditEventRow[]>("GET", `/audit/${id(issueId)}/events`),
    verifyChain: (issueId: string) => request<ChainVerification>("POST", `/audit/${id(issueId)}/verify`),
    getEvidence: (evidenceId: string) => request<EvidenceRecord>("GET", `/evidence/${id(evidenceId)}`),
    monitor: (issueId: string) => request<MonitorData>("GET", `/monitor/${id(issueId)}/agents`),
    getPlan: (issueId: string) => request<ExecutionPlan>("GET", `/plans/${id(issueId)}`),
    getApprovals: (issueId: string) => request<PlanApprovalsData>("GET", `/plans/${id(issueId)}/approvals`),
    approvePlan: (issueId: string, planHash: string, comments?: string) =>
      request<{ is_authorized: boolean }>("POST", `/plans/${id(issueId)}/approve`, { plan_hash: planHash, comments }),
    rejectPlan: (issueId: string, planHash: string, reason: string) =>
      request<{ is_authorized: boolean }>("POST", `/plans/${id(issueId)}/reject`, { plan_hash: planHash, reason }),
    startRun: (issueId: string, rawText: string, requestedMode = "SUPERVISED") =>
      request<Record<string, unknown>>("POST", `/runs/${id(issueId)}/start`, { raw_text: rawText, requested_mode: requestedMode }),
    switchMode: (issueId: string, mode: string) => request<Record<string, unknown>>("POST", `/runs/${id(issueId)}/mode`, { mode }),
    pauseRun: (issueId: string) => request<Record<string, unknown>>("POST", `/runs/${id(issueId)}/pause`),
    resumeRun: (issueId: string, background = false) =>
      request<Record<string, unknown>>(
        "POST",
        background ? `/runs/${id(issueId)}/resume?background=true` : `/runs/${id(issueId)}/resume`,
      ),
    cancelRun: (issueId: string) => request<Record<string, unknown>>("POST", `/runs/${id(issueId)}/cancel`),
    requestHuman: (issueId: string) => request<Record<string, unknown>>("POST", `/runs/${id(issueId)}/request-human`),
    resetRun: (issueId: string) => request<Record<string, unknown>>("POST", `/runs/${id(issueId)}/reset`),
    killSwitchStatus: (issueId?: string) =>
      request<{ engaged: boolean; global_engaged?: boolean; thread_engaged?: boolean }>(
        "GET",
        issueId ? `/kill-switch/status?issue_id=${id(issueId)}` : "/kill-switch/status",
      ),
    engageKillSwitch: (issueId?: string) => request<{ engaged: boolean }>("POST", "/kill-switch/engage", issueId ? { issue_id: issueId } : {}),
    disengageKillSwitch: (issueId?: string) => request<{ engaged: boolean }>("POST", "/kill-switch/disengage", issueId ? { issue_id: issueId } : {}),
    scorecards: () => request<ScorecardsData>("GET", "/autonomy/scorecards"),
    promoteAutonomy: (sopId: string, env: string) => request<{ status: string }>("POST", `/autonomy/${id(sopId)}/${id(env)}/promote`),
    getReport: (issueId: string) => request<RunReport>("GET", `/reports/${id(issueId)}`),
    streamUrl: (issueId: string) => `${base}/events/stream?issue_id=${id(issueId)}`,
    token,
  };
}

export type Api = ReturnType<typeof createApi>;
