import { useEffect, useRef } from "react";
import type { IssueSummary } from "../api/types";

const HEADLINE: Record<string, string> = {
  SUCCESS: "Resolved",
  FAILED: "Stopped: failed",
  NEEDS_HUMAN_INTERVENTION: "Stopped: needs a human",
  BLOCKED: "Stopped: blocked",
  STOPPED: "Stopped by an operator",
};

interface Props {
  issue: IssueSummary;
  onClose: () => void;
  onInspectReport?: () => void;
}

export function ResultPopup({ issue, onClose, onInspectReport }: Props) {
  const closeButton = useRef<HTMLButtonElement>(null);
  const status = issue.final_status ?? "";
  const resolved = status === "SUCCESS";

  useEffect(() => {
    closeButton.current?.focus();
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <div className="modal-backdrop">
      <div role="dialog" aria-modal="true" aria-labelledby="result-title" className={`modal ${resolved ? "modal-ok" : "modal-bad"}`}>
        <h2 id="result-title">
          {issue.issue_id}: {HEADLINE[status] ?? status}
        </h2>
        <p>{issue.title}</p>
        {!resolved && issue.reasons.length > 0 && (
          <>
            <h3>Why</h3>
            <ul>
              {issue.reasons.map((r) => (
                <li key={r} className="mono">
                  {r}
                </li>
              ))}
            </ul>
          </>
        )}
        <h3>Next step</h3>
        <p>{issue.next_action ?? "Review the report."}</p>
        <div className="modal-actions">
          {onInspectReport && (
            <button
              type="button"
              className="ghost"
              onClick={() => {
                onInspectReport();
                onClose();
              }}
            >
              Inspect Report
            </button>
          )}
          <button type="button" className="primary" ref={closeButton} onClick={onClose}>
            Close
          </button>
        </div>
      </div>
    </div>
  );
}
