import type { IssueSummary } from "../api/types";
import { Badge } from "./Badge";

interface Props {
  issues: IssueSummary[] | null;
  error: string | null;
  selected: string | null;
  onSelect: (issueId: string) => void;
}

export function IssueList({ issues, error, selected, onSelect }: Props) {
  const runningCount = issues?.filter((i) => !i.final_status && !["RECEIVED", "AWAITING_APPROVAL", "COMPLETED"].includes(i.state)).length ?? 0;
  const awaitingCount = issues?.filter((i) => !i.final_status && i.state === "AWAITING_APPROVAL").length ?? 0;
  const closedCount = issues?.filter((i) => Boolean(i.final_status) || i.state === "COMPLETED").length ?? 0;

  return (
    <nav className="panel issue-list" aria-label="Issues">
      <h2 className="panel-title">
        <span>Issues</span>
        {issues && <span className="mono">{issues.length} open</span>}
      </h2>
      {issues && issues.length > 0 && (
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
            <b>{closedCount}</b>
            <span>Closed</span>
          </div>
        </div>
      )}
      {error && (
        <p role="alert" className="error-text">
          Could not load issues: {error}
        </p>
      )}
      {!issues && !error && <p className="muted">Loading…</p>}
      {issues && issues.length === 0 && <p className="muted">No open issues.</p>}
      <ul>
        {issues?.map((issue) => (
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
              </span>
              <span className="issue-title">{issue.title}</span>
              <span className="issue-meta">
                <span className="mono">{issue.sop_id ?? "no SOP"}</span>
                <Badge value={issue.final_status ?? issue.state} />
                <span className="muted">
                  {issue.steps_done}/{issue.steps_total} steps
                </span>
              </span>
            </button>
          </li>
        ))}
      </ul>
    </nav>
  );
}
