import { type ReactNode, useEffect, useState } from "react";
import type { Api } from "../api/client";

interface Props {
  api: Api;
  issueId: string | null;
  issueTitle?: string | null;
  issueState?: string | null;
  currentMode: string | null;
  killSwitchEngaged?: boolean;
  onSelectIssue?: (issueId: string) => void;
  onTrackRun?: (issueId: string) => void;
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
  killSwitchEngaged,
  onSelectIssue,
  onTrackRun,
  onRefresh,
  children,
}: Props) {
  const [mode, setMode] = useState(currentMode ?? "SUPERVISED");
  const [killOn, setKillOn] = useState(Boolean(killSwitchEngaged));
  const [newId, setNewId] = useState("INC-2060");
  const [newText, setNewText] = useState("");
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (currentMode) setMode(currentMode);
  }, [currentMode, issueId]);

  useEffect(() => {
    if (killSwitchEngaged !== undefined) setKillOn(killSwitchEngaged);
  }, [killSwitchEngaged]);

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
  const st = issueState ?? null;
  const isTerminal =
    st === "COMPLETED" || st === "NEEDS_HUMAN" || Boolean(st && st.startsWith("STOPPED_"));
  const isRunningStage =
    st === "TRIAGED" || st === "PLANNED" || st === "POLICY_EVALUATED" || st === "EXECUTING" || st === "VERIFYING";
  const canStart = Boolean(issueId) && (!st || st === "RECEIVED" || st === "NEEDS_HUMAN" || st.startsWith("STOPPED_"));
  const canPause = Boolean(issueId) && (!st || isRunningStage || st === "AWAITING_APPROVAL");
  const canResume = Boolean(issueId) && (!st || st === "PAUSED" || st === "AWAITING_APPROVAL");
  const canCancel = Boolean(issueId) && (!st || !isTerminal);
  const canRequestHuman = Boolean(issueId) && (!st || !isTerminal);
  const canReset = Boolean(issueId) && (!st || st !== "RECEIVED");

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
                onTrackRun?.(targetId);
                await api.startRun(targetId, text, mode);
                onSelectIssue?.(targetId);
                // Only clear/advance fields the user has not edited while the
                // request was in flight; otherwise a slow submit can overwrite
                // the next ticket's ID or description.
                setNewText((current) => (current === text ? "" : current));
                setNewId((current) => (current === targetId ? nextIssueId(targetId) : current));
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
          disabled={!canStart}
          title={canStart ? "Start execution" : `Unavailable in ${st} state`}
          onClick={() => run(async () => {
            onTrackRun?.(issueId!);
            await api.startRun(issueId!, issueTitle || `Remediate ${issueId}`, mode);
          })}
        >
          Start
        </button>
        <button
          type="button"
          className="ghost"
          disabled={!canPause}
          title={canPause ? "Pause active execution" : "Only active or awaiting runs can pause"}
          onClick={() => run(() => api.pauseRun(issueId!))}
        >
          Pause
        </button>
        <button
          type="button"
          className={resumePrimary ? "primary" : "ghost"}
          disabled={!canResume}
          title={canResume ? "Resume paused execution" : "Only PAUSED or approved runs can resume"}
          onClick={() => run(async () => {
            onTrackRun?.(issueId!);
            await api.resumeRun(issueId!);
          })}
        >
          Resume
        </button>
        <button
          type="button"
          className="ghost"
          disabled={!canCancel}
          title={canCancel ? "Cancel run" : "Issue is already in a terminal state"}
          onClick={() => run(() => api.cancelRun(issueId!))}
        >
          Cancel
        </button>
        <button
          type="button"
          className="ghost"
          disabled={!canRequestHuman}
          title={canRequestHuman ? "Hand off to human operator" : "Issue is already in a terminal state"}
          onClick={() => run(() => api.requestHuman(issueId!))}
        >
          Request Human
        </button>
        <button
          type="button"
          className="ghost dock-reset"
          disabled={!canReset}
          title={canReset ? "Reset issue to RECEIVED" : "Already in RECEIVED state"}
          onClick={() => run(() => api.resetRun(issueId!))}
        >
          Reset
        </button>
      </div>
    </div>
  );
}
