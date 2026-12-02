import type { IssueSummary } from "../api/types";
import { Badge } from "./Badge";

interface Props {
  issues: IssueSummary[] | null;
  error: string | null;
  selected: string | null;
  onSelect: (issueId: string) => void;
}

export function IssueList({ issues, error, selected, onSelect }: Props) {
  return (
    <nav className="panel issue-list" aria-label="Issues">
      <h2 className="panel-title">Issues</h2>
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
