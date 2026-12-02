import { useEffect, useMemo, useRef, useState } from "react";
import type { StreamStatus } from "../api/sse";
import type { EventStatus, StreamItem } from "../api/types";
import { timeOfDay } from "../format";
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
}

export function LiveTerminal({ items, status, missedEvents }: Props) {
  const [agent, setAgent] = useState("");
  const [eventStatus, setEventStatus] = useState("");
  const [follow, setFollow] = useState(true);
  const bottom = useRef<HTMLDivElement>(null);

  const agents = useMemo(() => [...new Set(items.map((i) => i.event.agent))].sort(), [items]);
  const shown = items.filter(
    (i) => (!agent || i.event.agent === agent) && (!eventStatus || i.event.status === eventStatus),
  );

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
        <label className="checkbox">
          <input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} /> Follow
        </label>
      </div>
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
              <tr key={seq}>
                <td className="mono muted">{timeOfDay(event.timestamp)}</td>
                <td className="mono agent">{event.agent}</td>
                <td>
                  <Badge value={event.status} />
                </td>
                <td className="message">{event.message}</td>
                <td className="mono muted">{event.duration_ms !== null ? `${event.duration_ms} ms` : ""}</td>
                <td className="mono muted">{event.retry ? `retry ${event.retry}` : ""}</td>
                <td className="mono muted">{event.evidence_id ?? ""}</td>
              </tr>
            ))}
          </tbody>
        </table>
        <div ref={bottom} />
      </div>
    </section>
  );
}
