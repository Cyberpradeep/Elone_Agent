import { useEffect, useMemo, useRef, useState } from "react";
import type { StreamStatus } from "../api/sse";
import type { EventStatus, StreamItem } from "../api/types";
import { parseUtc, timeOfDay } from "../format";
import { Badge } from "./Badge";

const STATUSES: EventStatus[] = ["STARTED", "SUCCEEDED", "FAILED", "BLOCKED", "WARNING", "INFO"];

const STATUS_TEXT: Record<StreamStatus, string> = {
  connecting: "Connecting…",
  open: "Live",
  reconnecting: "Reconnecting…",
  unauthorized: "Signed out: sign in again",
  closed: "Not connected",
};

interface Props {
  items: StreamItem[];
  status: StreamStatus;
  missedEvents: boolean;
  onInspectEvidence?: (evidenceId: string) => void;
}

export function LiveTerminal({ items, status, missedEvents, onInspectEvidence }: Props) {
  const [agent, setAgent] = useState("");
  const [eventStatus, setEventStatus] = useState("");
  const [query, setQuery] = useState("");
  const [follow, setFollow] = useState(true);
  const bottom = useRef<HTMLDivElement>(null);

  const agents = useMemo(() => [...new Set(items.map((i) => i.event.agent))].sort(), [items]);
  const needle = query.trim().toLowerCase();
  const shown = items.filter(
    (i) =>
      (!agent || i.event.agent === agent) &&
      (!eventStatus || i.event.status === eventStatus) &&
      (!needle ||
        i.event.message.toLowerCase().includes(needle) ||
        i.event.agent.toLowerCase().includes(needle) ||
        i.event.event_type.toLowerCase().includes(needle)),
  );

  const summary = useMemo(() => {
    let failures = 0;
    let retries = 0;
    let totalDurationMs = 0;
    let currentStep: number | null = null;
    for (const { event } of items) {
      if (event.status === "FAILED" || event.status === "BLOCKED") failures += 1;
      if (event.retry && event.retry > 0) retries += 1;
      if (event.duration_ms !== null) totalDurationMs += event.duration_ms;
      if (event.step_number !== null) currentStep = event.step_number;
    }
    let spanMs = 0;
    if (items.length >= 2) {
      const t0 = parseUtc(items[0].event.timestamp).getTime();
      const t1 = parseUtc(items[items.length - 1].event.timestamp).getTime();
      if (Number.isFinite(t0) && Number.isFinite(t1)) spanMs = Math.max(0, Math.round(t1 - t0));
    }
    return { failures, retries, totalDurationMs, spanMs, currentStep };
  }, [items]);

  useEffect(() => {
    if (follow) bottom.current?.scrollIntoView?.({ block: "end" });
  }, [shown.length, follow]);

  return (
    <section className="terminal" aria-label="Live terminal">
      <div className="toolbar">
        <span className={`stream-status stream-${status}`} role="status">
          {STATUS_TEXT[status]}
        </span>
        <label>
          Agent{" "}
          <select value={agent} onChange={(e) => setAgent(e.target.value)}>
            <option value="">All</option>
            {agents.map((a) => (
              <option key={a}>{a}</option>
            ))}
          </select>
        </label>
        <label>
          Status{" "}
          <select value={eventStatus} onChange={(e) => setEventStatus(e.target.value)}>
            <option value="">All</option>
            {STATUSES.map((s) => (
              <option key={s}>{s}</option>
            ))}
          </select>
        </label>
        <input
          type="search"
          aria-label="Filter logs"
          className="term-search"
          placeholder="Filter command, host, error…"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
        <label className="checkbox">
          <input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} /> Follow
        </label>
      </div>

      {items.length > 0 && (
        <div className="term-metrics" aria-label="Execution summary">
          <span><b>{items.length}</b> events</span>
          {summary.currentStep !== null && <span>Step <b>S{summary.currentStep}</b></span>}
          <span>Active time <b>{summary.totalDurationMs} ms</b></span>
          <span>Wall span <b>{summary.spanMs} ms</b></span>
          {summary.retries > 0 && <span className="warn-txt"><b>{summary.retries}</b> retry event(s)</span>}
          {summary.failures > 0 && <span className="bad-txt"><b>{summary.failures}</b> failed/blocked</span>}
        </div>
      )}

      {missedEvents && (
        <p role="alert" className="notice">
          Some live events were missed while disconnected. The Audit trail tab has the complete history.
        </p>
      )}
      <div className="terminal-body" role="log" aria-live="polite">
        {shown.length === 0 && <p className="muted">Waiting for events…</p>}
        <table className="terminal-table">
          <tbody>
            {shown.map(({ seq, event }) => (
              <tr key={seq} className={event.status === "FAILED" || event.status === "BLOCKED" ? "term-row-bad" : ""}>
                <td className="mono muted">{timeOfDay(event.timestamp)}</td>
                <td className="mono agent">{event.agent}</td>
                <td className="mono muted">{event.step_number !== null ? `S${event.step_number}` : "—"}</td>
                <td>
                  <Badge value={event.status} />
                </td>
                <td className="message">{event.message}</td>
                <td className="mono muted">{event.duration_ms !== null ? `${event.duration_ms} ms` : ""}</td>
                <td className="mono muted">{event.retry ? `retry ${event.retry}` : ""}</td>
                <td className="mono muted">
                  {event.evidence_id ? (
                    onInspectEvidence ? (
                      <button
                        type="button"
                        className="evd-btn mono"
                        onClick={() => onInspectEvidence(event.evidence_id!)}
                      >
                        {event.evidence_id}
                      </button>
                    ) : (
                      event.evidence_id
                    )
                  ) : (
                    ""
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        <div ref={bottom} />
      </div>
    </section>
  );
}
