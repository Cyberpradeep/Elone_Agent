import { Fragment, useState } from "react";
import type { AuditEventRow, ChainVerification } from "../api/types";
import { shortHash, timeOfDay } from "../format";

interface Props {
  events: AuditEventRow[] | null;
  error: string | null;
  onVerify: () => Promise<ChainVerification>;
}

export function AuditTab({ events, error, onVerify }: Props) {
  const [result, setResult] = useState<ChainVerification | null>(null);
  const [verifyError, setVerifyError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [open, setOpen] = useState<number | null>(null);

  const verify = async () => {
    setBusy(true);
    setVerifyError(null);
    try {
      setResult(await onVerify());
    } catch (err) {
      setResult(null);
      setVerifyError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <section aria-label="Audit trail">
      <div className="toolbar">
        <button type="button" className="primary" onClick={verify} disabled={busy}>
          {busy ? "Verifying…" : "Verify chain"}
        </button>
        {result && (
          <span role="status" className={result.valid ? "ok-text" : "error-text"}>
            {result.valid
              ? `Chain valid: ${result.events_checked} events checked, head ${shortHash(result.head_hash)}`
              : `Chain BROKEN at event ${result.first_bad_sequence}: ${result.reason}`}
          </span>
        )}
        {verifyError && (
          <span role="alert" className="error-text">
            Verification failed to run: {verifyError}
          </span>
        )}
      </div>
      {error && (
        <p role="alert" className="error-text">
          Could not load the audit trail: {error}
        </p>
      )}
      {events && events.length === 0 && <p className="muted">No audit events yet.</p>}
      {events && events.length > 0 && (
        <table className="data-table">
          <thead>
            <tr>
              <th>#</th>
              <th>Time</th>
              <th>Event</th>
              <th>Actor</th>
              <th>Hash</th>
              <th>Previous</th>
            </tr>
          </thead>
          <tbody>
            {events.map((e) => (
              <Fragment key={e.event_id}>
                <tr
                  className={result && !result.valid && result.first_bad_sequence === e.sequence_number ? "bad-row" : ""}
                >
                  <td>
                    <button
                      type="button"
                      className="link"
                      aria-expanded={open === e.sequence_number}
                      onClick={() => setOpen(open === e.sequence_number ? null : e.sequence_number)}
                    >
                      {e.sequence_number}
                    </button>
                  </td>
                  <td className="mono">{timeOfDay(e.timestamp)}</td>
                  <td className="mono">{e.event_type}</td>
                  <td className="mono">{e.actor}</td>
                  <td className="mono muted">{shortHash(e.event_hash)}</td>
                  <td className="mono muted">{shortHash(e.previous_event_hash)}</td>
                </tr>
                {open === e.sequence_number && (
                  <tr>
                    <td colSpan={6}>
                      <pre className="payload">{JSON.stringify(e.payload, null, 2)}</pre>
                    </td>
                  </tr>
                )}
              </Fragment>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
