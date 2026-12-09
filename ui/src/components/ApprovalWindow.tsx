import { useState } from "react";
import type { CurrentUser, PlanApprovalsData } from "../api/types";
import { getApprovalEligibility, parseUtc, shortHash } from "../format";
import { Badge } from "./Badge";

interface Props {
  data: PlanApprovalsData | null;
  currentUser?: CurrentUser | null;
  onApprove: (planHash: string, comments?: string) => Promise<void>;
  onReject: (planHash: string, reason: string) => Promise<void>;
}

export function ApprovalWindow({ data, currentUser, onApprove, onReject }: Props) {
  const [reason, setReason] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  if (!data) return null;

  const { request: req, record, is_authorized } = data;
  const required = req.risk_level >= 4 ? 2 : 1;
  const signed = record?.approver_ids?.length ?? 0;
  const minsLeft = Math.max(0, Math.round((parseUtc(req.expires_at).getTime() - Date.now()) / 60000));
  const eligibility = getApprovalEligibility(currentUser, data);

  async function act(fn: () => Promise<void>) {
    setBusy(true);
    setError(null);
    try {
      await fn();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="track-a" aria-label="Approval window">
      <div className="toolbar">
        <strong>Approval Gate</strong>
        <Badge value={req.risk_level >= 4 ? "FAILED" : "WARNING"} label={`Risk L${req.risk_level}`} />
        <Badge value={is_authorized ? "SUCCESS" : record?.status ?? "AWAITING_APPROVAL"} label={is_authorized ? "AUTHORIZED" : record?.status ?? "PENDING"} />
        <span className="muted mono" title={req.plan_hash}>Hash: {shortHash(req.plan_hash)}</span>
        <span className="muted">Requested by: <b className="mono">{req.requester_id}</b></span>
        <span className="muted">Approvers: {signed}/{required} ({record?.approver_ids.join(", ") || "none"})</span>
        <span className="muted">Expires in {minsLeft}m</span>
      </div>
      {error && <p role="alert" className="error-text">{error}</p>}
      {!is_authorized && eligibility.canApprove && (
        <div className="toolbar">
          <input aria-label="Approval or rejection reason" placeholder="Comment or rejection reason" value={reason} onChange={(e) => setReason(e.target.value)} />
          <button type="button" className="primary" disabled={busy} onClick={() => act(() => onApprove(req.plan_hash, reason || undefined))}>Approve</button>
          <button type="button" className="ghost" disabled={busy || reason.trim().length < 3} onClick={() => act(() => onReject(req.plan_hash, reason.trim()))}>Reject</button>
        </div>
      )}
      {!is_authorized && !eligibility.canApprove && eligibility.message && (
        <div className="notice-wait" role="status">
          {eligibility.message}
        </div>
      )}
    </section>
  );
}
