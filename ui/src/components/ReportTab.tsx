import type { RunReport } from "../api/types";
import { shortHash, timeOfDay } from "../format";
import { Badge } from "./Badge";

interface Props {
  report: RunReport | null;
  error: string | null;
  onInspectEvidence?: (evidenceId: string) => void;
}

export function ReportTab({ report, error, onInspectEvidence }: Props) {
  const preExecution = Boolean(
    report && report.reasons.length === 1 && report.reasons[0] === "REPORT_SNAPSHOT_BEFORE_EXECUTION",
  );

  return (
    <section aria-label="Report">
      {error && <p role="alert" className="error-text">Could not load report: {error}</p>}
      {report && (
        <>
          <div className="toolbar">
            <Badge value={preExecution ? "IDLE" : report.final_status} label={preExecution ? "NOT_EXECUTED_YET" : report.final_status} />
            <span className="muted">{report.sop_id ?? "No SOP"} {report.plan_hash ? `· ${shortHash(report.plan_hash)}` : ""}</span>
            <Badge value={report.audit_chain_valid ? "SUCCESS" : "FAILED"} label={report.audit_chain_valid ? `Audit valid (${report.audit_events} events)` : "Audit invalid"} />
            <Badge value={report.evidence_complete ? "SUCCESS" : "WARNING"} label={report.evidence_complete ? "Evidence complete" : "Missing evidence"} />
          </div>

          {preExecution ? (
            <p className="notice-info">
              This issue has not finished executing yet. Start or approve execution to populate step outcomes and evidence.
            </p>
          ) : (
            <>
              <p>{report.summary} <span className="muted">({report.summary_source})</span></p>
              <p className="muted">Next: {report.next_action}</p>
            </>
          )}

          {!preExecution && report.reasons.length > 0 && (
            <div className="reasons-box">
              <strong>Outcome reasons:</strong>
              <ul>
                {report.reasons.map((r) => (
                  <li key={r} className="mono">{r}</li>
                ))}
              </ul>
            </div>
          )}

          <table className="data-table">
            <thead>
              <tr>
                <th>Step</th>
                <th>Action</th>
                <th>Risk</th>
                <th>Status &amp; Attempts</th>
                <th>Verification</th>
                <th>Evidence</th>
              </tr>
            </thead>
            <tbody>
              {report.steps.map((s) => {
                const retries = Math.max(0, (s.attempts ?? 0) - 1);
                return (
                  <tr key={s.step_number}>
                    <td>
                      <div style={{ fontWeight: 600 }}>{s.step_number}. {s.title}</div>
                      {s.message && <div className="step-meta-line muted">{s.message}</div>}
                    </td>
                    <td className="mono">{s.action}</td>
                    <td><Badge value={s.risk_level >= 4 ? "FAILED" : s.risk_level === 3 ? "WARNING" : "SUCCESS"} label={`L${s.risk_level}`} /></td>
                    <td>
                      <Badge value={s.status} />
                      <div className="step-meta-line mono muted">
                        {s.attempts} attempt(s){retries > 0 ? ` · ${retries} retry` : ""}
                        {s.error_code ? ` · ${s.error_code}` : ""}
                      </div>
                    </td>
                    <td>
                      <Badge value={s.verification} /> {s.verification_summary ?? ""}
                    </td>
                    <td className="mono">
                      {s.evidence.length === 0 ? "—" : (
                        <div className="evd-links">
                          {s.evidence.map((e) =>
                            onInspectEvidence ? (
                              <button key={e.evidence_id} type="button" className="evd-btn mono" onClick={() => onInspectEvidence(e.evidence_id)}>
                                {e.evidence_id}
                              </button>
                            ) : (
                              <span key={e.evidence_id}>{e.evidence_id}</span>
                            ),
                          )}
                        </div>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>

          {report.approvals.length > 0 && (
            <>
              <h3>Approval History</h3>
              <table className="data-table">
                <thead><tr><th>Time</th><th>Event</th><th>Actor</th></tr></thead>
                <tbody>
                  {report.approvals.map((a, idx) => (
                    <tr key={idx}><td>{timeOfDay(a.at)}</td><td className="mono">{a.event_type}</td><td className="mono">{a.actor}</td></tr>
                  ))}
                </tbody>
              </table>
            </>
          )}
        </>
      )}
    </section>
  );
}
