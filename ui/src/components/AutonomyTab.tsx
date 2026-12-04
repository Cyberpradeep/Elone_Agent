import { useState } from "react";
import type { ScorecardsData } from "../api/types";
import { Badge } from "./Badge";

interface Props {
  data: ScorecardsData | null;
  error: string | null;
  onPromote: (sopId: string, env: string) => Promise<{ status: string }>;
}

export function AutonomyTab({ data, error, onPromote }: Props) {
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);

  async function handlePromote(sopId: string, env: string) {
    setErr(null);
    setMsg(null);
    try {
      const res = await onPromote(sopId, env);
      setMsg(`${sopId} (${env}): ${res.status}`);
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    }
  }

  return (
    <section aria-label="Autonomy">
      {(error || err) && <p role="alert" className="error-text">{error ?? err}</p>}
      {msg && <p className="ok-text">{msg}</p>}
      {data && (
        <>
          <p className="muted">Qualification threshold: {data.qualification_threshold} consecutive clean runs (2 distinct L4 approvers to promote).</p>
          <table className="data-table">
            <thead>
              <tr><th>SOP</th><th>Env</th><th>Mode</th><th>Streak</th><th>Runs</th><th>Status</th><th>Action</th></tr>
            </thead>
            <tbody>
              {data.scorecards.length === 0 && <tr><td colSpan={7} className="muted">No SOP runs recorded yet.</td></tr>}
              {data.scorecards.map((r) => (
                <tr key={`${r.sop_id}-${r.environment}`}>
                  <td className="mono">{r.sop_id}</td>
                  <td>{r.environment}</td>
                  <td><Badge value={r.active_mode === "POLICY_BASED" ? "SUCCESS" : "STARTED"} label={r.active_mode} /></td>
                  <td>{r.consecutive_successes}/{data.qualification_threshold}</td>
                  <td>{r.successful_runs}/{r.total_runs}</td>
                  <td><Badge value={r.is_promoted ? "SUCCESS" : r.is_qualified ? "WARNING" : "IDLE"} label={r.is_promoted ? "PROMOTED" : r.is_qualified ? "ELIGIBLE" : "TRAINING"} /></td>
                  <td>{!r.is_promoted && <button type="button" className="ghost" onClick={() => handlePromote(r.sop_id, r.environment)}>Promote</button>}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </section>
  );
}
