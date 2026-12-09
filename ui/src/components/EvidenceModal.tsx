import { useEffect, useRef } from "react";
import type { EvidenceRecord } from "../api/types";
import { shortHash, timeOfDay } from "../format";
import { Badge } from "./Badge";

interface Props {
  evidenceId: string | null;
  record: EvidenceRecord | null;
  loading: boolean;
  error: string | null;
  onClose: () => void;
}

export function EvidenceModal({ evidenceId, record, loading, error, onClose }: Props) {
  const closeRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!evidenceId) return;
    closeRef.current?.focus();
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [evidenceId, onClose]);

  if (!evidenceId) return null;

  const content = (record?.content ?? {}) as Record<string, unknown>;
  const output = (typeof content.output === "object" && content.output !== null
    ? content.output
    : content) as Record<string, unknown>;
  const mode = typeof output.mode === "string" ? output.mode : null;
  const command = typeof output.command === "string" ? output.command : null;
  const exitCode = typeof output.exit_code === "number" ? output.exit_code : null;
  const stdout = typeof output.stdout === "string" ? output.stdout : null;
  const stderr = typeof output.stderr === "string" ? output.stderr : null;
  const errCode = typeof content.error_code === "string" ? content.error_code : null;
  const errMsg = typeof content.error_message === "string" ? content.error_message : null;
  const parsed = typeof output.parsed_fields === "object" && output.parsed_fields !== null
    ? (output.parsed_fields as Record<string, unknown>)
    : null;

  return (
    <div className="modal-backdrop" onClick={(e) => e.target === e.currentTarget && onClose()}>
      <div role="dialog" aria-modal="true" aria-labelledby="evd-title" className="modal modal-wide">
        <header className="evd-head">
          <div>
            <h2 id="evd-title" className="mono">{evidenceId}</h2>
            {record && (
              <div className="evd-meta">
                <Badge value={record.kind === "ERROR" ? "FAILED" : "AVAILABLE"} label={record.kind} />
                {record.step_number !== null && <span className="muted">Step {record.step_number}</span>}
                {mode && <Badge value={mode === "real" ? "SUCCEEDED" : "INFO"} label={`mode: ${mode}`} />}
                {exitCode !== null && <Badge value={exitCode === 0 ? "PASSED" : "FAILED"} label={`exit=${exitCode}`} />}
                <span className="muted">{timeOfDay(record.captured_at)}</span>
                <span className="mono muted" title={record.content_sha256}>sha256: {shortHash(record.content_sha256)}</span>
              </div>
            )}
          </div>
          <button type="button" className="ghost" ref={closeRef} onClick={onClose}>Close</button>
        </header>

        {loading && <p className="muted">Loading evidence record…</p>}
        {error && <p role="alert" className="error-text">Could not load evidence: {error}</p>}

        {record && (
          <div className="evd-body">
            {errCode && (
              <p className="error-text mono">
                <strong>{errCode}</strong>{errMsg ? ` — ${errMsg}` : ""}
              </p>
            )}
            {command && (
              <div className="evd-block">
                <div className="evd-label">Command executed</div>
                <pre className="payload">{command}</pre>
              </div>
            )}
            {stdout !== null && stdout !== "" && (
              <div className="evd-block">
                <div className="evd-label">Standard output (stdout)</div>
                <pre className="payload">{stdout}</pre>
              </div>
            )}
            {stderr !== null && stderr !== "" && (
              <div className="evd-block">
                <div className="evd-label error-text">Standard error (stderr)</div>
                <pre className="payload">{stderr}</pre>
              </div>
            )}
            {parsed && Object.keys(parsed).length > 0 && (
              <div className="evd-block">
                <div className="evd-label">Parsed fields</div>
                <div className="kv-grid">
                  {Object.entries(parsed).map(([k, v]) => (
                    <div key={k} className="kv-item">
                      <span className="mono muted">{k}</span>
                      <span className="mono">{typeof v === "string" ? v : JSON.stringify(v)}</span>
                    </div>
                  ))}
                </div>
              </div>
            )}
            <details className="evd-raw" open={!command && stdout === null && stderr === null}>
              <summary className="muted">Raw evidence JSON {record.truncated ? "(truncated)" : ""}</summary>
              <pre className="payload">{JSON.stringify(record.content, null, 2)}</pre>
            </details>
          </div>
        )}
      </div>
    </div>
  );
}
