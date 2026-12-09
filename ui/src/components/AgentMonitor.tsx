import type { AgentStats, MonitorData } from "../api/types";
import { money } from "../format";
import { Badge } from "./Badge";

const PIPELINE_ROLES: { agent: string; title: string; subtitle: string }[] = [
  { agent: "a1_intake", title: "A1 · Intake & SOP Triage", subtitle: "Sanitizer · Bounded LLM + BM25" },
  { agent: "a2_planner", title: "A2 · Execution Planning", subtitle: "Immutable plan_hash compiler" },
  { agent: "a3_discovery", title: "A3 · Discovery & Locks", subtitle: "CMDB environment · Fencing leases" },
  { agent: "a4_policy", title: "A4 · Policy & Risk Gate", subtitle: "Risk rules · Approval gate" },
  { agent: "a5_executor", title: "A5 · Step Executor", subtitle: "Deterministic · Retries · No LLM" },
  { agent: "output_validator", title: "A4 · Output Validator", subtitle: "Bounded step output interpreter" },
  { agent: "a6_verifier", title: "A6 · Verifier & Summary", subtitle: "Independent probe + report" },
];

const ROLE_META = Object.fromEntries(PIPELINE_ROLES.map((r) => [r.agent, r]));

function idleRow(agent: string): AgentStats {
  return {
    agent,
    status: "IDLE",
    current_task: null,
    calls: 0,
    latency_ms_total: 0,
    latency_ms_last: null,
    latency_ms_avg: null,
    tokens_in: 0,
    tokens_out: 0,
    cost_usd: 0,
    cost_complete: true,
    tool_calls: 0,
    retries: 0,
    last_error: null,
  };
}

export function AgentMonitor({ data, error }: { data: MonitorData | null; error: string | null }) {
  const byAgent = new Map((data?.agents ?? []).map((a) => [a.agent, a]));
  const rows: AgentStats[] = [
    ...PIPELINE_ROLES.map((r) => byAgent.get(r.agent) ?? idleRow(r.agent)),
    ...(data?.agents ?? []).filter((a) => !ROLE_META[a.agent]),
  ];

  const totalLatencyMs = (data?.agents ?? []).reduce((sum, a) => sum + (a.latency_ms_total ?? a.latency_ms_last ?? 0), 0);
  const totalCalls = (data?.agents ?? []).reduce((sum, a) => sum + a.calls, 0);
  const workingAgent = rows.find((r) => r.status === "WORKING");

  return (
    <aside className="panel agent-monitor" aria-label="Agent monitor">
      <h2 className="panel-title">
        <span>Agent monitor</span>
        <Badge value={workingAgent ? "WORKING" : "IDLE"} label={workingAgent ? "WORKING" : "IDLE"} />
      </h2>
      {error && (
        <p role="alert" className="error-text">
          Could not load agent data: {error}
        </p>
      )}
      <div className="kpi-strip" aria-label="Telemetry summary">
        <div className="kpi-mini tone-info">
          <b>{totalCalls}</b>
          <span>Calls</span>
        </div>
        <div className="kpi-mini tone-ok">
          <b>{totalLatencyMs} ms</b>
          <span>Latency</span>
        </div>
        <div className={`kpi-mini ${(data?.totals.retries ?? 0) > 0 ? "tone-warn" : ""}`}>
          <b>{data?.totals.retries ?? 0}</b>
          <span>Retries</span>
        </div>
      </div>

      {rows.map((a) => {
        const meta = ROLE_META[a.agent];
        const inactive = a.calls === 0 && a.tool_calls === 0 && a.status === "IDLE" && !a.last_error;
        return (
          <article
            key={a.agent}
            className={`agent-card${a.status === "WORKING" ? " working" : ""}${inactive ? " agent-idle-dim" : ""}`}
            aria-label={a.agent}
          >
            <header>
              <div>
                <div className="agent-card-title">{meta ? meta.title : a.agent}</div>
                <div className="agent-card-sub mono">{meta ? meta.subtitle : a.agent}</div>
              </div>
              <Badge value={a.status} />
            </header>
            {a.current_task && <p className="muted">{a.current_task}</p>}
            <div className="agent-metrics-grid">
              <div>
                <span>lat</span>
                <b>{a.latency_ms_last !== null ? `${a.latency_ms_last} ms` : "0 ms"}</b>
              </div>
              <div>
                <span>calls</span>
                <b>{a.calls}</b>
              </div>
              <div>
                <span>in / out</span>
                <b>{a.tokens_in} / {a.tokens_out}</b>
              </div>
              <div>
                <span>cost</span>
                <b>{money(a.cost_usd, a.cost_complete)}</b>
              </div>
              <div>
                <span>tools</span>
                <b>{a.tool_calls}</b>
              </div>
              <div>
                <span>retry</span>
                <b>{a.retries}</b>
              </div>
            </div>
            {a.last_error && (
              <div className="agent-last-err mono">
                <span className="muted">error: </span>
                <span className="error-text">{a.last_error}</span>
              </div>
            )}
          </article>
        );
      })}
      {data && data.agents.length > 0 && (
        <footer className="totals">
          Run total: {data.totals.tool_calls} tool calls, {data.totals.retries} retries,{" "}
          {data.totals.tokens_in + data.totals.tokens_out} tokens, {money(data.totals.cost_usd, data.totals.cost_complete)}
        </footer>
      )}
    </aside>
  );
}
