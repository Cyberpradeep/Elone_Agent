import { type ReactNode, useEffect, useState } from "react";
import type { Api } from "../api/client";

interface Props {
  api: Api;
  issueId: string | null;
  issueTitle?: string | null;
  issueState?: string | null;
  currentMode: string | null;
  onSelectIssue?: (issueId: string) => void;
  onRefresh: () => void;
  children?: ReactNode;
}

function nextIssueId(current: string): string {
  const m = current.trim().match(/^INC-(\d+)$/);
  if (!m) return "INC-2061";
  return `INC-${Number(m[1]) + 1}`;
}

export function RunControls({
  api,
  issueId,
  issueTitle,
  issueState,
  currentMode,
  onSelectIssue,
  onRefresh,
  children,
}: Props) {
  const [mode, setMode] = useState(currentMode ?? "SUPERVISED");
  const [killOn, setKillOn] = useState(false);
  const [newId, setNewId] = useState("INC-2060");
  const [newText, setNewText] = useState("");
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (currentMode) setMode(currentMode);
  }, [currentMode, issueId]);

  async function run(fn: () => Promise<unknown>) {
    setError(null);
    try {
      await fn();
      onRefresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  const startPrimary = !issueState || issueState === "RECEIVED" || issueState.startsWith("STOPPED") || issueState === "NEEDS_HUMAN";
  const resumePrimary = issueState === "PAUSED";

  return (
    <div className="controls-shell" role="region" aria-label="Execution controls">
      <div className="controls-utility">
        <div className="controls-left">
          <label className="mode-wrap">
            <span>Mode</span>
            <select
              aria-label="Execution mode"
              value={mode}
              onChange={(e) => {
                const nextMode = e.target.value;
                setMode(nextMode);
                if (issueId) void run(() => api.switchMode(issueId, nextMode));
              }}
            >
              <option value="SHADOW">SHADOW</option>
              <option value="SUPERVISED">SUPERVISED</option>
              <option value="POLICY_BASED">POLICY_BASED</option>
            </select>
          </label>
          <button
            type="button"
            className={`ghost danger-btn${killOn ? " armed" : ""}`}
            onClick={() => run(async () => {
              await (killOn ? api.disengageKillSwitch() : api.engageKillSwitch());
              setKillOn(!killOn);
            })}
          >
            {killOn ? "Disengage Kill Switch" : "Kill Switch"}
          </button>
        </div>

        <div className="controls-ticket">
          <input
            aria-label="New issue ID"
            className="new-id-input mono"
            value={newId}
            onChange={(e) => setNewId(e.target.value)}
            placeholder="INC-2060"
          />
          <input
            aria-label="Custom ticket description"
            className="ticket-input"
            value={newText}
            onChange={(e) => setNewText(e.target.value)}
            placeholder="Type live ticket (e.g. Please unblock Code.exe for Pradeep)"
          />
          <button
            type="button"
            className="primary"
            disabled={newText.trim().length < 3}
            onClick={() => {
              const targetId = /^INC-\d{4,8}$/.test(newId.trim()) ? newId.trim() : "INC-2060";
              const text = newText.trim();
              void run(async () => {
                await api.startRun(targetId, text, mode);
                onSelectIssue?.(targetId);
                setNewText("");
                setNewId(nextIssueId(targetId));
              });
            }}
          >
            Submit Ticket
          </button>
        </div>
        {error && <span role="alert" className="error-text controls-error">{error}</span>}
      </div>

      {children}

      <div className="controls-dock" aria-label="Run actions">
        <button
          type="button"
          className={startPrimary ? "primary" : "ghost"}
          disabled={!issueId}
          onClick={() => run(() => api.startRun(issueId!, issueTitle || `Remediate ${issueId}`, mode))}
        >
          Start
        </button>
        <button type="button" className="ghost" disabled={!issueId} onClick={() => run(() => api.pauseRun(issueId!))}>Pause</button>
        <button
          type="button"
          className={resumePrimary ? "primary" : "ghost"}
          disabled={!issueId}
          onClick={() => run(() => api.resumeRun(issueId!))}
        >
          Resume
        </button>
        <button type="button" className="ghost" disabled={!issueId} onClick={() => run(() => api.cancelRun(issueId!))}>Cancel</button>
        <button type="button" className="ghost" disabled={!issueId} onClick={() => run(() => api.requestHuman(issueId!))}>Request Human</button>
        <button type="button" className="ghost dock-reset" disabled={!issueId} onClick={() => run(() => api.resetRun(issueId!))}>Reset</button>
      </div>
    </div>
  );
}
