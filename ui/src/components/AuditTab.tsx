import { Fragment, useMemo, useState } from "react";
import type { AuditEventRow, ChainVerification } from "../api/types";
import { parseUtc, shortHash, timeOfDay } from "../format";
import { Badge } from "./Badge";

interface Props {
  events: AuditEventRow[] | null;
  error: string | null;
  onVerify: () => Promise<ChainVerification>;
  onInspectEvidence?: (evidenceId: string) => void;
}

const ACTOR_LABELS: Record<string, string> = {
  a1_intake: "A1 · Intake & Triage",
  a2_planner: "A2 · Execution Planner",
  a3_discovery: "A3 · CMDB Discovery & Locks",
  a4_policy: "A4 · Policy & Risk Engine",
  a5_executor: "A5 · Step Executor",
  output_validator: "A4 · Output Validator",
  a6_verifier: "A6 · Verification & Summary",
  engine_runtime: "Orchestrator Runtime",
};

interface ParsedAuditSummary {
  summary: string;
  status: string;
  stepNumber: number | null;
  durationMs: number | null;
  retries: number;
  evidenceIds: string[];
}

function invDurationMs(inv: Record<string, unknown>): number | null {
  if (typeof inv.started_at !== "string" || typeof inv.finished_at !== "string") return null;
  const diff = parseUtc(inv.finished_at).getTime() - parseUtc(inv.started_at).getTime();
  return Number.isFinite(diff) && diff >= 0 ? Math.round(diff) : null;
}

function summarizeAudit(e: AuditEventRow): ParsedAuditSummary {
  const p = (e.payload ?? {}) as Record<string, unknown>;
  const stepNumber = typeof p.step_number === "number" ? p.step_number : null;
  let status = "INFO";
  let summary = e.event_type.replace(/_/g, " ").toLowerCase();
  let durationMs = typeof p.duration_ms === "number" ? p.duration_ms : null;
  let retries = typeof p.retries === "number" ? p.retries : 0;
  const evidenceIds: string[] = Array.isArray(p.evidence_ids)
    ? p.evidence_ids.filter((x): x is string => typeof x === "string")
    : [];

  if (e.event_type === "ISSUE_RECEIVED") {
    if (p.match_source || p.prompt_injection_detected || p.error) {
      const matched = p.matched_sop ? String(p.matched_sop) : null;
      status = p.prompt_injection_detected || p.error ? "BLOCKED" : matched ? "SUCCEEDED" : "WARNING";
      const conf = typeof p.confidence === "number" ? ` (${Math.round(p.confidence * 100)}%)` : "";
      summary = `Intake [${String(p.match_source ?? "error")}${conf}]: ${matched ? `matched ${matched}` : String(p.error ?? p.status_reason ?? "no SOP")}`;
    } else {
      status = "STARTED";
      summary = p.raw_text_preview
        ? `Received [${String(p.source ?? "MANUAL")}] (${String(p.priority ?? "P3")}): ${String(p.raw_text_preview)}`
        : `Received from ${String(p.source ?? "unknown")}`;
    }
  } else if (e.event_type === "PLAN_GENERATED") {
    status = "SUCCEEDED";
    summary = `Compiled ${String(p.sop_id ?? "SOP")} v${String(p.version ?? "?")} (${String(p.steps_total ?? "?")} steps, plan ${shortHash(String(p.plan_hash ?? ""))})`;
  } else if (e.event_type === "POLICY_EVALUATED") {
    status = p.requires_human_approval ? "WARNING" : "SUCCEEDED";
    summary = `Env ${String(p.environment ?? "?")} · Risk L${String(p.overall_risk ?? "?")} · Mode ${String(p.effective_mode ?? "?")} (${p.requires_human_approval ? `${String(p.required_approver_count ?? 1)} approver(s) required` : "auto-approved"})`;
  } else if (e.event_type === "APPROVAL_REQUESTED") {
    status = "AWAITING_APPROVAL";
    summary = `Requested L${String(p.risk_level ?? "?")} approval (${String(p.request_id ?? "")}) — ${String(p.required_approvers ?? 1)} approver(s)`;
  } else if (e.event_type === "APPROVAL_GRANTED") {
    status = "SUCCEEDED";
    summary = `Approved by ${e.actor}`;
  } else if (e.event_type === "APPROVAL_REJECTED") {
    status = "BLOCKED";
    summary = `Rejected by ${e.actor}${p.reason ? `: ${String(p.reason)}` : ""}`;
  } else if (e.event_type === "STEP_STARTED") {
    status = "STARTED";
    summary = `Step ${stepNumber ?? "?"} started: ${String(p.tool ?? "")}.${String(p.operation ?? "")}`;
  } else if (e.event_type === "STEP_FINISHED") {
    status = typeof p.status === "string" ? p.status : "INFO";
    const att = typeof p.attempts === "number" ? p.attempts : 0;
    retries = typeof p.retries === "number" ? p.retries : Math.max(0, att - 1);
    const attStr = att > 0 ? ` (${att} attempt${att === 1 ? "" : "s"}${retries > 0 ? `, ${retries} retry` : ""})` : "";
    const msg = p.message ? ` — ${String(p.message)}` : "";
    const err = p.error_code ? ` [${String(p.error_code)}]` : "";
    summary = `Step ${stepNumber ?? "?"} ${status}${err}${attStr}${msg}`;
  } else if (e.event_type === "STEP_VERIFIED") {
    const ver = (p.verification ?? {}) as Record<string, unknown>;
    status = typeof ver.status === "string" ? ver.status : "INFO";
    summary = `Step ${stepNumber ?? "?"} verification ${status}${ver.summary ? ` — ${String(ver.summary)}` : ""}`;
    if (Array.isArray(ver.evidence_ids)) {
      for (const id of ver.evidence_ids) {
        if (typeof id === "string" && !evidenceIds.includes(id)) evidenceIds.push(id);
      }
    }
  } else if (e.event_type === "TOOL_INVOKED") {
    const phase = String(p.phase ?? "");
    if (phase === "intake") {
      const matched = p.matched_sop ? String(p.matched_sop) : null;
      status = p.prompt_injection_detected ? "BLOCKED" : matched ? "SUCCEEDED" : "WARNING";
      const conf = typeof p.confidence === "number" ? ` (${Math.round(p.confidence * 100)}%)` : "";
      summary = `Triage [${String(p.match_source ?? "deterministic")}]${conf}: ${matched ? `matched ${matched}` : String(p.status_reason ?? "no SOP")}`;
    } else if (phase === "discovery") {
      const blocked = Array.isArray(p.blocked_reasons) ? p.blocked_reasons : [];
      status = blocked.length > 0 ? "WARNING" : "SUCCEEDED";
      const hosts = Array.isArray(p.hosts) && p.hosts.length > 0 ? ` on ${(p.hosts as string[]).join(", ")}` : "";
      summary = `CMDB Discovery [${String(p.target_environment ?? "?")}]: ${String(p.steps_ready ?? 0)}/${String(p.steps_total ?? 0)} steps ready${hosts}`;
    } else if (phase === "locks") {
      status = "SUCCEEDED";
      const locks = Array.isArray(p.locks) ? p.locks.length : 0;
      summary = `Acquired ${locks} resource lock(s)`;
    } else if (phase === "output_validation") {
      const dec = String(p.decision ?? "CONTINUE");
      const ok = p.step_ok !== false;
      status = ok ? "SUCCEEDED" : "FAILED";
      const vars = (p.extracted_variables ?? {}) as Record<string, unknown>;
      const varTxt = Object.keys(vars).length > 0 ? ` · vars=${JSON.stringify(vars)}` : "";
      summary = `Validator [${String(p.source ?? "deterministic")}] → ${dec}${varTxt}: ${String(p.reasoning ?? "")}`;
    } else if (phase === "intent") {
      const att = typeof p.attempt === "number" ? p.attempt : 1;
      retries = Math.max(0, att - 1);
      status = att > 1 ? "WARNING" : "STARTED";
      const reason = p.retry_reason ? ` after ${String(p.retry_reason)}` : "";
      const wait = typeof p.backoff_ms === "number" ? ` (wait ${p.backoff_ms} ms)` : "";
      summary = `Calling ${String(p.tool ?? "")}.${String(p.operation ?? "")} — attempt ${att}${reason}${wait}`;
    } else if (phase === "result") {
      const inv = (p.invocation ?? {}) as Record<string, unknown>;
      const outcome = String(inv.outcome ?? "INFO");
      status = outcome === "SUCCESS" ? "SUCCEEDED" : outcome === "TIMEOUT_UNKNOWN" ? "WARNING" : outcome;
      durationMs = invDurationMs(inv);
      const att = typeof inv.attempt === "number" ? inv.attempt : 1;
      retries = Math.max(0, att - 1);
      const out = (inv.output ?? null) as Record<string, unknown> | null;
      const modeTag = out && typeof out.mode === "string" ? ` [${out.mode}]` : "";
      const exitStr = out && typeof out.exit_code === "number" ? ` exit=${out.exit_code}` : "";
      const errStr = inv.error_code ? ` ${String(inv.error_code)}` : "";
      summary = `${String(inv.tool_name ?? "")}.${String(inv.operation ?? "")}${modeTag} -> ${outcome}${errStr}${exitStr}`;
      if (Array.isArray(inv.evidence_ids)) {
        for (const id of inv.evidence_ids) {
          if (typeof id === "string" && !evidenceIds.includes(id)) evidenceIds.push(id);
        }
      }
    } else if (phase === "verification_read") {
      status = "STARTED";
      summary = `Verification probe ${String(p.tool ?? "")}.${String(p.operation ?? "")} (obs #${String(p.observation ?? 1)})`;
    }
  } else if (e.event_type === "RUN_COMPLETED" || e.event_type === "RUN_STOPPED") {
    status = e.event_type === "RUN_COMPLETED" ? "SUCCEEDED" : "WARNING";
    const reasons = Array.isArray(p.reasons) && p.reasons.length > 0 ? `: ${(p.reasons as string[]).join(", ")}` : "";
    summary = `${String(p.final_status ?? e.event_type)} (${String(p.steps_executed ?? 0)}/${String(p.steps_total ?? 0)} steps)${reasons}`;
  }

  return { summary, status, stepNumber, durationMs, retries, evidenceIds };
}

function fmtDuration(ms: number): string {
  if (ms < 1000) return `${ms} ms`;
  return `${(ms / 1000).toFixed(2)} s`;
}

export function AuditTab({ events, error, onVerify, onInspectEvidence }: Props) {
  const [result, setResult] = useState<ChainVerification | null>(null);
  const [verifyError, setVerifyError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [open, setOpen] = useState<number | null>(null);
  const [openAgent, setOpenAgent] = useState<string | null>(null);
  const [openAgentPayload, setOpenAgentPayload] = useState<string | null>(null);
  const [view, setView] = useState<"both" | "agents" | "ledger">("both");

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

  const timeline = useMemo(() => {
    if (!events || events.length === 0) return { rows: [], totalMs: 0, groups: [] };
    let prevTime = parseUtc(events[0].timestamp).getTime();
    const firstTime = prevTime;
    const rows = events.map((e) => {
      const t = parseUtc(e.timestamp).getTime();
      const deltaMs = Number.isFinite(t) && Number.isFinite(prevTime) ? Math.max(0, Math.round(t - prevTime)) : 0;
      prevTime = t;
      return { event: e, deltaMs, parsed: summarizeAudit(e) };
    });
    const lastTime = parseUtc(events[events.length - 1].timestamp).getTime();
    const totalMs = Number.isFinite(lastTime) && Number.isFinite(firstTime) ? Math.max(0, Math.round(lastTime - firstTime)) : 0;

    const byActor = new Map<string, typeof rows>();
    for (const r of rows) {
      const list = byActor.get(r.event.actor) ?? [];
      list.push(r);
      byActor.set(r.event.actor, list);
    }

    const groups = [...byActor.entries()].map(([actor, items]) => {
      const explicitMs = items.reduce((acc, it) => acc + (it.parsed.durationMs ?? 0), 0);
      const t0 = parseUtc(items[0].event.timestamp).getTime();
      const t1 = parseUtc(items[items.length - 1].event.timestamp).getTime();
      const spanMs = Number.isFinite(t0) && Number.isFinite(t1) ? Math.max(0, Math.round(t1 - t0)) : 0;
      const durationMs = explicitMs > 0 ? explicitMs : spanMs;
      const retries = items.reduce((acc, it) => Math.max(acc, it.parsed.retries), 0);
      const hasFail = items.some((it) => ["FAILED", "BLOCKED", "ERROR"].includes(it.parsed.status));
      const hasWarn = items.some((it) => ["WARNING", "AWAITING_APPROVAL", "STOPPED", "OUTCOME_UNKNOWN"].includes(it.parsed.status));
      const groupStatus = hasFail ? "FAILED" : hasWarn ? "WARNING" : "SUCCEEDED";
      const steps = [...new Set(items.map((it) => it.parsed.stepNumber).filter((s): s is number => s !== null))];
      return { actor, label: ACTOR_LABELS[actor] ?? actor, items, durationMs, retries, groupStatus, steps };
    });

    return { rows, totalMs, groups };
  }, [events]);

  return (
    <section aria-label="Audit trail">
      <div className="toolbar">
        <button type="button" className="primary" onClick={verify} disabled={busy}>
          {busy ? "Verifying…" : "Verify chain"}
        </button>
        {events && events.length > 0 && (
          <div className="seg-group" role="group" aria-label="Audit view">
            <button type="button" className={`seg-btn${view === "both" ? " active" : ""}`} onClick={() => setView("both")}>Both</button>
            <button type="button" className={`seg-btn${view === "agents" ? " active" : ""}`} onClick={() => setView("agents")}>By Agent</button>
            <button type="button" className={`seg-btn${view === "ledger" ? " active" : ""}`} onClick={() => setView("ledger")}>Hash Ledger</button>
          </div>
        )}
        {events && events.length > 0 && (
          <span className="muted mono">
            {events.length} events · span {fmtDuration(timeline.totalMs)}
          </span>
        )}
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

      {events && events.length > 0 && (view === "both" || view === "agents") && (
        <div className="agent-audit-list" aria-label="Agent executions">
          <h3 style={{ marginTop: 4 }}>Agent Executions (click to inspect logs)</h3>
          {timeline.groups.map((g) => {
            const isOpen = openAgent === g.actor;
            const toneClass = g.groupStatus === "FAILED" ? " audit-card-bad" : g.retries > 0 || g.groupStatus === "WARNING" ? " audit-card-warn" : "";
            return (
              <div key={g.actor} className={`audit-agent-card${toneClass}${isOpen ? " open" : ""}`}>
                <button
                  type="button"
                  className="audit-agent-toggle"
                  aria-expanded={isOpen}
                  onClick={() => setOpenAgent(isOpen ? null : g.actor)}
                >
                  <span className="audit-agent-title">
                    <span className="caret mono">{isOpen ? "▾" : "▸"}</span>
                    <strong>{g.label}</strong>
                    <span className="mono muted">({g.actor})</span>
                  </span>
                  <span className="audit-agent-stats">
                    <Badge value={g.groupStatus} />
                    {g.steps.length > 0 && <span className="mono muted">Steps: {g.steps.map((s) => `S${s}`).join(", ")}</span>}
                    <span className="mono muted">{g.items.length} log(s)</span>
                    {g.retries > 0 && <Badge value="WARNING" label={`${g.retries} retry`} />}
                    <span className="mono">{fmtDuration(g.durationMs)}</span>
                  </span>
                </button>
                {isOpen && (
                  <div className="audit-agent-logs">
                    {g.items.map(({ event: e, deltaMs, parsed }) => {
                      const jsonOpen = openAgentPayload === e.event_id;
                      return (
                        <div key={e.event_id} className="audit-log-entry">
                          <div className="audit-log-head">
                            <span className="mono muted">#{e.sequence_number}</span>
                            <span className="mono muted">{timeOfDay(e.timestamp)}</span>
                            <span className="mono muted">+{deltaMs} ms</span>
                            {parsed.stepNumber !== null && <span className="pill-sub mono">S{parsed.stepNumber}</span>}
                            <Badge value={parsed.status} label={e.event_type} />
                            <span className="audit-log-summary">{parsed.summary}</span>
                            <span className="audit-log-right">
                              {parsed.durationMs !== null && <span className="mono muted">{parsed.durationMs} ms</span>}
                              {parsed.evidenceIds.map((id) =>
                                onInspectEvidence ? (
                                  <button key={id} type="button" className="evd-btn mono" onClick={() => onInspectEvidence(id)}>
                                    {id}
                                  </button>
                                ) : (
                                  <span key={id} className="mono muted">{id}</span>
                                ),
                              )}
                              <button
                                type="button"
                                className="evd-btn mono"
                                onClick={() => setOpenAgentPayload(jsonOpen ? null : e.event_id)}
                              >
                                {jsonOpen ? "Hide JSON" : "JSON"}
                              </button>
                            </span>
                          </div>
                          {jsonOpen && <pre className="payload">{JSON.stringify(e.payload, null, 2)}</pre>}
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {events && events.length > 0 && (view === "both" || view === "ledger") && (
        <>
          <h3>Tamper-Evident Hash Ledger</h3>
          <table className="data-table">
            <thead>
              <tr>
                <th>#</th>
                <th>Time</th>
                <th>+Delta</th>
                <th>Event</th>
                <th>Execution Detail</th>
                <th>Actor</th>
                <th>Hash</th>
                <th>Previous</th>
              </tr>
            </thead>
            <tbody>
              {timeline.rows.map(({ event: e, deltaMs, parsed }) => (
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
                    <td className="mono muted">+{deltaMs} ms</td>
                    <td className="mono">{e.event_type}</td>
                    <td>
                      <div>{parsed.summary}</div>
                      {parsed.evidenceIds.length > 0 && (
                        <div className="evd-links">
                          {parsed.evidenceIds.map((id) =>
                            onInspectEvidence ? (
                              <button key={id} type="button" className="evd-btn mono" onClick={() => onInspectEvidence(id)}>
                                {id}
                              </button>
                            ) : (
                              <span key={id} className="mono muted">{id}</span>
                            ),
                          )}
                        </div>
                      )}
                    </td>
                    <td className="mono">{e.actor}</td>
                    <td className="mono muted">{shortHash(e.event_hash)}</td>
                    <td className="mono muted">{shortHash(e.previous_event_hash)}</td>
                  </tr>
                  {open === e.sequence_number && (
                    <tr>
                      <td colSpan={8}>
                        <pre className="payload">{JSON.stringify(e.payload, null, 2)}</pre>
                      </td>
                    </tr>
                  )}
                </Fragment>
              ))}
            </tbody>
          </table>
        </>
      )}
    </section>
  );
}
