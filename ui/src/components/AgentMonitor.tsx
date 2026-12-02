import type { MonitorData } from "../api/types";
import { money } from "../format";
import { Badge } from "./Badge";

export function AgentMonitor({ data, error }: { data: MonitorData | null; error: string | null }) {
  return (
    <aside className="panel agent-monitor" aria-label="Agent monitor">
      <h2 className="panel-title">Agent monitor</h2>
      {error && (
        <p role="alert" className="error-text">
          Could not load agent data: {error}
        </p>
      )}
      {data && data.agents.length === 0 && <p className="muted">No agent activity yet.</p>}
      {data?.agents.map((a) => (
        <article key={a.agent} className="agent-card" aria-label={a.agent}>
          <header>
            <span className="mono">{a.agent}</span>
            <Badge value={a.status} />
          </header>
          {a.current_task && <p className="muted">{a.current_task}</p>}
          <dl>
            <dt>Latency</dt>
            <dd>{a.latency_ms_last !== null ? `${a.latency_ms_last} ms (avg ${a.latency_ms_avg} ms)` : "—"}</dd>
            <dt>Tokens</dt>
            <dd>
              {a.tokens_in} in / {a.tokens_out} out
            </dd>
            <dt>Cost</dt>
            <dd>{money(a.cost_usd, a.cost_complete)}</dd>
            <dt>Tool calls</dt>
            <dd>{a.tool_calls}</dd>
            <dt>Retries</dt>
            <dd>{a.retries}</dd>
            <dt>Last error</dt>
            <dd className={a.last_error ? "error-text" : ""}>{a.last_error ?? "none"}</dd>
          </dl>
        </article>
      ))}
      {data && data.agents.length > 0 && (
        <footer className="totals">
          Run total: {data.totals.tool_calls} tool calls, {data.totals.retries} retries,{" "}
          {data.totals.tokens_in + data.totals.tokens_out} tokens, {money(data.totals.cost_usd, data.totals.cost_complete)}
        </footer>
      )}
    </aside>
  );
}
