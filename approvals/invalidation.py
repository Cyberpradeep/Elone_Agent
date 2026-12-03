"""Approval Auto-Invalidation & Unanswered Escalation (Module A8, Edge Case 30).

Provides:
- Auto-invalidation (ApprovalStatusEnum.INVALIDATED) when plan_hash changes,
  SOP is superseded/deactivated, or target endpoint state drifts.
- SLA escalation scanning for unanswered PENDING approval requests.
"""

from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set
from contracts.approval import ApprovalRecord, ApprovalStatusEnum
from approvals.engine import ApprovalManager


def invalidate_requests_for_plan(
    manager: ApprovalManager,
    plan_hash: str,
    reason: str = "Plan hash or target endpoint state changed",
    current_time: Optional[datetime] = None,
) -> List[str]:
    """Invalidate all PENDING or APPROVED records bound to plan_hash."""
    now = current_time or datetime.utcnow()
    invalidated_ids: List[str] = []
    with manager._lock:
        for req_id, req in manager._requests.items():
            if req.plan_hash != plan_hash:
                continue
            rec = manager._records.get(req_id)
            if rec and rec.status in (ApprovalStatusEnum.PENDING, ApprovalStatusEnum.APPROVED):
                manager._records[req_id] = ApprovalRecord(
                    request_id=req_id,
                    status=ApprovalStatusEnum.INVALIDATED,
                    approver_ids=list(rec.approver_ids),
                    rejection_reason=reason,
                    decided_at=now,
                )
                invalidated_ids.append(req_id)
    return invalidated_ids


def invalidate_on_change(
    manager: ApprovalManager,
    old_plan_hash: str,
    new_plan_hash: Optional[str] = None,
    state_drifted: bool = False,
    sop_changed: bool = False,
    current_time: Optional[datetime] = None,
) -> List[str]:
    """Cancel active approvals when plan changes, SOP updates, or endpoint state drifts."""
    reasons: List[str] = []
    if new_plan_hash and new_plan_hash != old_plan_hash:
        reasons.append("plan_hash changed")
    if state_drifted:
        reasons.append("target resource state drifted")
    if sop_changed:
        reasons.append("SOP version or status changed")
    if not reasons:
        return []
    return invalidate_requests_for_plan(
        manager=manager,
        plan_hash=old_plan_hash,
        reason="; ".join(reasons),
        current_time=current_time,
    )


class ApprovalEscalator:
    """Identifies unanswered PENDING approvals exceeding SLA and prepares escalations."""

    def __init__(
        self,
        manager: ApprovalManager,
        escalation_after_minutes: int = 30,
        escalation_target: str = "oncall_lead",
    ) -> None:
        self.manager = manager
        self.escalation_after_minutes = escalation_after_minutes
        self.escalation_target = escalation_target
        self._escalated_ids: Set[str] = set()

    def scan_and_escalate(self, current_time: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """Return escalation alerts for pending approvals overdue beyond SLA."""
        now = current_time or datetime.utcnow()
        threshold = timedelta(minutes=self.escalation_after_minutes)
        escalations: List[Dict[str, Any]] = []

        with self.manager._lock:
            for req_id, req in self.manager._requests.items():
                if req_id in self._escalated_ids:
                    continue
                rec = self.manager._records.get(req_id)
                if not rec or rec.status != ApprovalStatusEnum.PENDING:
                    continue
                if now <= req.expires_at and (now - req.created_at) >= threshold:
                    self._escalated_ids.add(req_id)
                    escalations.append({
                        "request_id": req_id,
                        "plan_hash": req.plan_hash,
                        "risk_level": req.risk_level,
                        "requester_id": req.requester_id,
                        "escalated_to": self.escalation_target,
                        "pending_minutes": int((now - req.created_at).total_seconds() // 60),
                    })
        return escalations
