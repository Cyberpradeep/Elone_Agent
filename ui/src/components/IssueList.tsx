import { useState } from "react";
import type { IssueSummary } from "../api/types";
import { Badge } from "./Badge";

interface Props {
  issues: IssueSummary[] | null;
  error: string | null;
  selected: string | null;
  onSelect: (issueId: string) => void;
}

export function IssueList({ issues, error, selected, onSelect }: Props) {
  const [query, setQuery] = useState("");
  const needle = query.trim().toLowerCase();

  const runningCount =
    issues?.filter(
      (i) =>
        !i.final_status &&
        !["RECEIVED", "AWAITING_APPROVAL", "PAUSED", "COMPLETED", "NEEDS_HUMAN"].includes(i.state) &&
        !i.state.startsWith("STOPPED_"),
    ).length ?? 0;
  const awaitingCount =
    issues?.filter((i) => !i.final_status && (i.state === "AWAITING_APPROVAL" || i.state === "PAUSED")).length ?? 0;
  const resolvedCount =
    issues?.filter((i) => i.final_status === "SUCCESS" || (!i.final_status && i.state === "COMPLETED")).length ?? 0;
  const attentionCount =
    issues?.filter(
      (i) =>
        (i.final_status && i.final_status !== "SUCCESS") ||
        i.state === "NEEDS_HUMAN" ||
        i.state.startsWith("STOPPED_"),
    ).length ?? 0;

  const shown = issues?.filter(
    (i) =>
      !needle ||
      i.issue_id.toLowerCase().includes(needle) ||
      i.title.toLowerCase().includes(needle) ||
      (i.sop_id ?? "").toLowerCase().includes(needle),
  );

  return (
    <nav className="panel issue-list" aria-label="Issues">
      <h2 className="panel-title">
        <span>Issues</span>
        {issues && (
          <span className="mono">
            {issues.length} open{attentionCount > 0 ? ` · ${attentionCount} attn` : ""}
          </span>
        )}
      </h2>
      {issues && issues.length > 0 && (
        <>
          <div className="kpi-strip" aria-label="Issue summary">
            <div className="kpi-mini tone-info">
              <b>{runningCount}</b>
              <span>Running</span>
            </div>
            <div className="kpi-mini tone-warn">
              <b>{awaitingCount}</b>
              <span>Awaiting</span>
            </div>
            <div className="kpi-mini tone-ok">
              <b>{resolvedCount}</b>
              <span>Resolved</span>
            </div>
          </div>
          <input
            type="search"
            className="issue-filter"
            aria-label="Filter issues"
            placeholder="Filter INC, SOP, host…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </>
      )}
      {error && (
        <p role="alert" className="error-text">
          Could not load issues: {error}
        </p>
      )}
      {!issues && !error && <p className="muted">Loading…</p>}
      {issues && issues.length === 0 && <p className="muted">No open issues.</p>}
      <ul>
        {shown?.map((issue) => {
          const pct = issue.steps_total > 0 ? Math.min(100, Math.round((issue.steps_done / issue.steps_total) * 100)) : 0;
          return (
            <li key={issue.issue_id}>
              <button
                type="button"
                className={`issue-row${issue.issue_id === selected ? " selected" : ""}`}
                aria-current={issue.issue_id === selected ? "true" : undefined}
                onClick={() => onSelect(issue.issue_id)}
              >
                <span className="issue-head">
                  <span className={`priority priority-${issue.priority}`}>{issue.priority}</span>
                  <span className="issue-id">{issue.issue_id}</span>
                  <Badge value={issue.final_status ?? issue.state} />
                </span>
                <span className="issue-title">{issue.title}</span>
                <span className="issue-meta">
                  <span className="mono">{issue.sop_id ?? "no SOP"}</span>
                  <span className="muted mono">
                    {issue.steps_done}/{issue.steps_total} steps
                  </span>
                </span>
                {issue.steps_total > 0 && (
                  <span className="issue-progress" aria-hidden="true">
                    <span className="issue-progress-fill" style={{ width: `${pct}%` }} />
                  </span>
                )}
              </button>
            </li>
          );
        })}
      </ul>
    </nav>
  );
}
