import { useState } from "react";
import type { Api } from "../api/client";

interface Props {
  api: Api;
  issueId: string | null;
  currentMode: string | null;
  onRefresh: () => void;
}

export function RunControls({ api, issueId, currentMode, onRefresh }: Props) {
  const [mode, setMode] = useState(currentMode ?? "SUPERVISED");
  const [killOn, setKillOn] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function run(fn: () => Promise<unknown>) {
    setError(null);
    try {
      await fn();
      onRefresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  return (
    <div className="controls-bar" role="region" aria-label="Execution controls">
      <label>
        Mode{" "}
        <select aria-label="Execution mode" value={mode} onChange={(e) => { setMode(e.target.value); if (issueId) void run(() => api.switchMode(issueId, e.target.value)); }}>
          <option value="SHADOW">SHADOW</option>
          <option value="SUPERVISED">SUPERVISED</option>
          <option value="POLICY_BASED">POLICY_BASED</option>
        </select>
      </label>
      <button type="button" className="primary" disabled={!issueId} onClick={() => run(() => api.startRun(issueId!, `Remediate ${issueId}`, mode))}>Start</button>
      <button type="button" className="ghost" disabled={!issueId} onClick={() => run(() => api.pauseRun(issueId!))}>Pause</button>
      <button type="button" className="ghost" disabled={!issueId} onClick={() => run(() => api.resumeRun(issueId!))}>Resume</button>
      <button type="button" className="ghost" disabled={!issueId} onClick={() => run(() => api.cancelRun(issueId!))}>Cancel</button>
      <button type="button" className="ghost" disabled={!issueId} onClick={() => run(() => api.requestHuman(issueId!))}>Request Human</button>
      <button type="button" className="ghost" disabled={!issueId} onClick={() => run(() => api.resetRun(issueId!))}>Reset</button>
      <button type="button" className="ghost danger-btn" onClick={() => run(async () => { await (killOn ? api.disengageKillSwitch() : api.engageKillSwitch()); setKillOn(!killOn); })}>
        {killOn ? "Disengage Kill Switch" : "Kill Switch"}
      </button>
      {error && <span role="alert" className="error-text">{error}</span>}
    </div>
  );
}
