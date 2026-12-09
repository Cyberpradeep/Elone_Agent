import type { AuditEventRow, CurrentUser, ExecutionPlan, PlanApprovalsData, StreamItem } from "../api/types";
import { shortHash } from "../format";
import { ApprovalWindow } from "./ApprovalWindow";
import { Badge } from "./Badge";

interface Props {
  plan: ExecutionPlan | null;
  approvals: PlanApprovalsData | null;
  currentUser?: CurrentUser | null;
  error: string | null;
  events?: StreamItem[];
  auditEvents?: AuditEventRow[] | null;
  onInspectEvidence?: (evidenceId: string) => void;
  onApprove: (planHash: string, comments?: string) => Promise<void>;
  onReject: (planHash: string, reason: string) => Promise<void>;
}

const riskTone = (r: number) => (r >= 4 ? "FAILED" : r === 3 ? "WARNING" : r === 2 ? "STARTED" : "SUCCESS");

interface StepRuntimeState {
  status: string;
  durationMs: number | null;
  attempts: number;
  retries: number;
  detail: string | null;
  validationNote: string | null;
  verification: string | null;
  evidenceIds: string[];
}

function buildStepMap(events?: StreamItem[], auditEvents?: AuditEventRow[] | null): Map<number, StepRuntimeState> {
  const map = new Map<number, StepRuntimeState>();
  const ensure = (stepNum: number) => {
    let cur = map.get(stepNum);
    if (!cur) {
      cur = { status: "PENDING", durationMs: null, attempts: 0, retries: 0, detail: null, validationNote: null, verification: null, evidenceIds: [] };
      map.set(stepNum, cur);
    }
    return cur;
  };

  if (auditEvents && auditEvents.length > 0) {
    for (const ev of auditEvents) {
      const p = ev.payload ?? {};
      const stepNum = typeof p.step_number === "number" ? p.step_number : null;
      if (!stepNum) continue;
      const cur = ensure(stepNum);
      if (ev.event_type === "STEP_STARTED") {
        cur.status = "RUNNING";
      } else if (ev.event_type === "TOOL_INVOKED" && p.phase === "result") {
        const inv = (p.invocation ?? {}) as Record<string, unknown>;
        const att = typeof inv.attempt === "number" ? inv.attempt : 1;
        cur.attempts = Math.max(cur.attempts, att);
        cur.retries = Math.max(cur.retries, Math.max(0, att - 1));
        const evd = Array.isArray(inv.evidence_ids) ? inv.evidence_ids : [];
        for (const id of evd) {
          if (typeof id === "string" && !cur.evidenceIds.includes(id)) cur.evidenceIds.push(id);
        }
      } else if (ev.event_type === "TOOL_INVOKED" && p.phase === "output_validation") {
        const dec = String(p.decision ?? "CONTINUE");
        cur.validationNote = `${dec}: ${String(p.reasoning ?? "")}`;
      } else if (ev.event_type === "STEP_FINISHED") {
        cur.status = typeof p.status === "string" ? p.status : cur.status;
        if (typeof p.duration_ms === "number") cur.durationMs = p.duration_ms;
        if (typeof p.attempts === "number") cur.attempts = p.attempts;
        if (typeof p.retries === "number") cur.retries = p.retries;
        if (typeof p.message === "string" && p.message) cur.detail = p.message;
        else if (typeof p.error_code === "string" && p.error_code) cur.detail = p.error_code;
        const evd = Array.isArray(p.evidence_ids) ? p.evidence_ids : [];
        for (const id of evd) {
          if (typeof id === "string" && !cur.evidenceIds.includes(id)) cur.evidenceIds.push(id);
        }
      } else if (ev.event_type === "STEP_VERIFIED") {
        const ver = (p.verification ?? {}) as Record<string, unknown>;
        if (typeof ver.status === "string") cur.verification = ver.status;
      }
    }
    return map;
  }

  for (const { event } of events ?? []) {
    if (!event.step_number) continue;
    const cur = ensure(event.step_number);
    if (event.event_type === "STEP_STARTED") {
      cur.status = "RUNNING";
      cur.attempts = Math.max(cur.attempts, 1);
    } else if (event.event_type === "STEP_FINISHED") {
      cur.status = event.status === "SUCCEEDED" ? "SUCCEEDED" : event.status === "FAILED" ? "FAILED" : event.status === "BLOCKED" ? "BLOCKED" : "WARNING";
      if (event.duration_ms !== null) cur.durationMs = event.duration_ms;
      if (event.retry !== null) cur.retries = Math.max(cur.retries, event.retry);
      cur.detail = event.message;
    } else if (event.event_type === "TOOL_INVOKED" && event.agent === "output_validator") {
      cur.validationNote = event.message;
    } else if (event.event_type === "TOOL_INVOKED") {
      const m = event.message.match(/attempt\s+(\d+)/i);
      if (m) {
        const att = Number(m[1]);
        cur.status = "RUNNING";
        cur.attempts = Math.max(cur.attempts, att);
        cur.retries = Math.max(cur.retries, Math.max(0, att - 1));
        cur.detail = event.message;
      }
      if (event.duration_ms !== null) cur.durationMs = (cur.durationMs ?? 0) + event.duration_ms;
      if (event.retry !== null) cur.retries = Math.max(cur.retries, event.retry);
    } else if (event.event_type === "STEP_VERIFIED") {
      cur.verification = event.status;
    }
    if (event.evidence_id && !cur.evidenceIds.includes(event.evidence_id)) {
      cur.evidenceIds.push(event.evidence_id);
    }
  }
  return map;
}

function ParameterPreview({ params }: { params: Record<string, unknown> }) {
  const entries = Object.entries(params ?? {});
  if (entries.length === 0) return <span className="muted">none</span>;
  return (
    <div className="param-list">
      {entries.map(([k, v]) => {
        const text = typeof v === "string" ? v : JSON.stringify(v);
        const long = text.length > 72 || text.includes("\n");
        return (
          <div key={k} className="param-row">
            <span className="param-key mono">{k}:</span>
            {long ? (
              <code className="param-code">{text}</code>
            ) : (
              <span className="mono">{text}</span>
            )}
          </div>
        );
      })}
    </div>
  );
}

export function ExecutionPlanTab({ plan, approvals, currentUser, error, events, auditEvents, onInspectEvidence, onApprove, onReject }: Props) {
  const stepStates = buildStepMap(events, auditEvents);
  const hasRuntime = stepStates.size > 0;
  const doneCount = plan
    ? plan.steps.filter((s) => {
        const st = stepStates.get(s.step_number)?.status;
        return st && !["PENDING", "RUNNING"].includes(st);
      }).length
    : 0;
  const pct = plan && plan.steps.length > 0 ? Math.round((doneCount / plan.steps.length) * 100) : 0;

  return (
    <section aria-label="Execution plan">
      {error && <p role="alert" className="error-text">Could not load plan: {error}</p>}
      {!plan && !error && <p className="muted">No execution plan registered yet. Click Start to run A1-A4.</p>}
      {plan && (
        <>
          <div className="toolbar">
            <strong>{plan.sop.sop_id}</strong> <span className="muted">v{plan.sop.version} · {plan.sop.classification}</span>
            <span className="mono muted" title={plan.plan_hash}>plan_hash: {shortHash(plan.plan_hash)}</span>
            <span className="muted">{hasRuntime ? `${doneCount}/${plan.steps.length} done` : `${plan.steps.length} step(s)`}</span>
          </div>
          {hasRuntime && (
            <div className="plan-progress" aria-label="Step progress">
              <div className="plan-progress-bar">
                <div className="plan-progress-fill" style={{ width: `${pct}%` }} />
              </div>
              <span className="mono muted">{pct}%</span>
            </div>
          )}
          <ApprovalWindow data={approvals} currentUser={currentUser} onApprove={onApprove} onReject={onReject} />
          <table className="data-table">
            <thead>
              <tr>
                <th>Step</th>
                <th>Title &amp; Logic</th>
                <th>Action</th>
                <th>Risk</th>
                {hasRuntime && <th>Execution</th>}
                <th>Parameters</th>
                <th>Rollback / Gate</th>
              </tr>
            </thead>
            <tbody>
              {plan.steps.map((s) => {
                const rt = stepStates.get(s.step_number);
                return (
                  <tr key={s.step_number}>
                    <td className="mono">{s.step_number}</td>
                    <td>
                      <div style={{ fontWeight: 600 }}>{s.title}</div>
                      {s.step_type && s.step_type !== "tool_call" && (
                        <span className="pill-sub mono">{s.step_type}</span>
                      )}
                      {s.execute_if && (
                        <div className="step-meta-line mono muted">if: {s.execute_if}</div>
                      )}
                      {s.parse_instruction && (
                        <div className="step-meta-line muted">parse: {s.parse_instruction}</div>
                      )}
                    </td>
                    <td className="mono">{s.tool_name}.{s.operation}</td>
                    <td><Badge value={riskTone(s.risk_level)} label={`L${s.risk_level}`} /></td>
                    {hasRuntime && (
                      <td>
                        <Badge value={rt?.status ?? "IDLE"} label={rt?.status ?? "PENDING"} />
                        {rt && (rt.attempts > 0 || rt.retries > 0 || rt.durationMs !== null) && (
                          <div className="step-meta-line mono muted">
                            {rt.attempts > 0 ? `${rt.attempts} att` : ""}
                            {rt.retries > 0 ? ` · ${rt.retries} retry` : ""}
                            {rt.durationMs !== null ? ` · ${rt.durationMs} ms` : ""}
                          </div>
                        )}
                        {rt?.verification && (
                          <div className="step-meta-line">
                            <Badge value={rt.verification} label={`verify: ${rt.verification}`} />
                          </div>
                        )}
                        {rt?.detail && <div className="step-meta-line muted">{rt.detail}</div>}
                        {rt?.validationNote && <div className="step-meta-line muted">{rt.validationNote}</div>}
                        {rt && rt.evidenceIds.length > 0 && (
                          <div className="evd-links">
                            {rt.evidenceIds.map((id) =>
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
                    )}
                    <td><ParameterPreview params={s.parameters} /></td>
                    <td>{s.rollback_step ? "Rollback defined" : "No rollback"} {s.requires_approval ? "· Approval" : ""}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </>
      )}
    </section>
  );
}
