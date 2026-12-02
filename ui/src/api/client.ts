import type {
  AuditEventRow,
  ChainVerification,
  IssueSummary,
  MonitorData,
  RequiredTool,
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
  async function request<T>(method: "GET" | "POST", path: string): Promise<T> {
    const response = await fetchImpl(`${base}${path}`, {
      method,
      headers: { Authorization: `Bearer ${token}`, Accept: "application/json" },
    });
    if (!response.ok) {
      let detail = response.statusText || `HTTP ${response.status}`;
      try {
        const body = (await response.json()) as { detail?: unknown };
        if (typeof body.detail === "string") detail = body.detail;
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
    monitor: (issueId: string) => request<MonitorData>("GET", `/monitor/${id(issueId)}/agents`),
    streamUrl: (issueId: string) => `${base}/events/stream?issue_id=${id(issueId)}`,
    token,
  };
}

export type Api = ReturnType<typeof createApi>;
