import type { ExecutionPlan, PlanApprovalsData } from "../api/types";
import { shortHash } from "../format";
import { ApprovalWindow } from "./ApprovalWindow";
import { Badge } from "./Badge";

interface Props {
  plan: ExecutionPlan | null;
  approvals: PlanApprovalsData | null;
  error: string | null;
  onApprove: (planHash: string, comments?: string) => Promise<void>;
  onReject: (planHash: string, reason: string) => Promise<void>;
}

const riskTone = (r: number) => (r >= 4 ? "FAILED" : r === 3 ? "WARNING" : r === 2 ? "STARTED" : "SUCCESS");

export function ExecutionPlanTab({ plan, approvals, error, onApprove, onReject }: Props) {
  return (
    <section aria-label="Execution plan">
      {error && <p role="alert" className="error-text">Could not load plan: {error}</p>}
      {!plan && !error && <p className="muted">No execution plan registered yet. Click Start to run A1-A4.</p>}
      {plan && (
        <>
          <div className="toolbar">
            <strong>{plan.sop.sop_id}</strong> <span className="muted">v{plan.sop.version} · {plan.sop.classification}</span>
            <span className="mono muted" title={plan.plan_hash}>plan_hash: {shortHash(plan.plan_hash)}</span>
          </div>
          <ApprovalWindow data={approvals} onApprove={onApprove} onReject={onReject} />
          <table className="data-table">
            <thead>
              <tr><th>Step</th><th>Title</th><th>Action</th><th>Risk</th><th>Parameters</th><th>Rollback / Gate</th></tr>
            </thead>
            <tbody>
              {plan.steps.map((s) => (
                <tr key={s.step_number}>
                  <td>{s.step_number}</td>
                  <td>{s.title}</td>
                  <td className="mono">{s.tool_name}.{s.operation}</td>
                  <td><Badge value={riskTone(s.risk_level)} label={`L${s.risk_level}`} /></td>
                  <td className="mono">{JSON.stringify(s.parameters)}</td>
                  <td>{s.rollback_step ? "Rollback defined" : "No rollback"} {s.requires_approval ? "· Approval" : ""}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </section>
  );
}
