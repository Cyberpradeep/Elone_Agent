import type { RunReport } from "../api/types";
import { shortHash, timeOfDay } from "../format";
import { Badge } from "./Badge";

export function ReportTab({ report, error }: { report: RunReport | null; error: string | null }) {
  return (
    <section aria-label="Report">
      {error && <p role="alert" className="error-text">Could not load report: {error}</p>}
      {report && (
        <>
          <div className="toolbar">
            <Badge value={report.final_status} />
            <span className="muted">{report.sop_id ?? "No SOP"} {report.plan_hash ? `· ${shortHash(report.plan_hash)}` : ""}</span>
            <Badge value={report.audit_chain_valid ? "SUCCESS" : "FAILED"} label={report.audit_chain_valid ? `Audit valid (${report.audit_events} events)` : "Audit invalid"} />
            <Badge value={report.evidence_complete ? "SUCCESS" : "WARNING"} label={report.evidence_complete ? "Evidence complete" : "Missing evidence"} />
          </div>
          <p>{report.summary} <span className="muted">({report.summary_source})</span></p>
          <p className="muted">Next: {report.next_action}</p>
          <table className="data-table">
            <thead>
              <tr><th>Step</th><th>Action</th><th>Status</th><th>Verification</th><th>Evidence</th></tr>
            </thead>
            <tbody>
              {report.steps.map((s) => (
                <tr key={s.step_number}>
                  <td>{s.step_number}. {s.title}</td>
                  <td className="mono">{s.action}</td>
                  <td><Badge value={s.status} /></td>
                  <td><Badge value={s.verification} /> {s.verification_summary ?? ""}</td>
                  <td className="mono">{s.evidence.map((e) => e.evidence_id).join(", ") || "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {report.approvals.length > 0 && (
            <>
              <h3>Approval History</h3>
              <table className="data-table">
                <thead><tr><th>Time</th><th>Event</th><th>Actor</th></tr></thead>
                <tbody>
                  {report.approvals.map((a, idx) => (
                    <tr key={idx}><td>{timeOfDay(a.at)}</td><td>{a.event_type}</td><td>{a.actor}</td></tr>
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
