"""Audit event -> live terminal event (B8).

The live terminal is fed only from audit events (via the outbox), so it can
never show something the audit log does not hold.
"""

from datetime import datetime
from typing import Any, Dict, Optional

from contracts.audit import AuditEvent, AuditEventTypeEnum
from contracts.events import EngineEvent, EventStatusEnum

S = EventStatusEnum

OUTCOME_STATUS = {
    "SUCCESS": S.SUCCEEDED,
    "FAILED": S.FAILED,
    "TIMEOUT_UNKNOWN": S.WARNING,
    "REJECTED": S.BLOCKED,
    "SKIPPED_ALREADY_DONE": S.SUCCEEDED,
}
STEP_STATUS = {
    "SUCCEEDED": S.SUCCEEDED,
    "SKIPPED_ALREADY_DONE": S.SUCCEEDED,
    "SKIPPED_CONDITION": S.SUCCEEDED,
    "FAILED": S.FAILED,
    "BLOCKED": S.BLOCKED,
    "STOPPED": S.WARNING,
    "OUTCOME_UNKNOWN": S.WARNING,
}
VERIFICATION_STATUS = {"PASSED": S.SUCCEEDED, "FAILED": S.FAILED, "INCONCLUSIVE": S.WARNING}
TYPE_STATUS = {
    AuditEventTypeEnum.ISSUE_RECEIVED: S.INFO,
    AuditEventTypeEnum.PLAN_GENERATED: S.SUCCEEDED,
    AuditEventTypeEnum.POLICY_EVALUATED: S.SUCCEEDED,
    AuditEventTypeEnum.APPROVAL_REQUESTED: S.INFO,
    AuditEventTypeEnum.APPROVAL_GRANTED: S.SUCCEEDED,
    AuditEventTypeEnum.APPROVAL_REJECTED: S.BLOCKED,
    AuditEventTypeEnum.RUN_COMPLETED: S.SUCCEEDED,
    AuditEventTypeEnum.RUN_STOPPED: S.WARNING,
}


def _safe(value: Any, limit: int = 64) -> str:
    """Short single-line token for messages."""
    return " ".join(str(value if value is not None else "").split())[:limit]


def _duration_ms(invocation: Dict[str, Any]) -> Optional[int]:
    try:
        started = datetime.fromisoformat(invocation["started_at"])
        finished = datetime.fromisoformat(invocation["finished_at"])
    except (KeyError, TypeError, ValueError):
        return None
    return max(0, int((finished - started).total_seconds() * 1000))


def to_engine_event(audit: AuditEvent) -> EngineEvent:
    p: Dict[str, Any] = audit.payload or {}
    step = p.get("step_number") if isinstance(p.get("step_number"), int) and p.get("step_number", 0) >= 1 else None
    status, message = TYPE_STATUS.get(audit.event_type, S.INFO), audit.event_type.value.replace("_", " ").lower()
    duration = retry = evidence = None

    if audit.event_type == AuditEventTypeEnum.STEP_STARTED:
        status, message = S.STARTED, f"Step {step}: {_safe(p.get('tool'))}.{_safe(p.get('operation'))} started"
    elif audit.event_type == AuditEventTypeEnum.TOOL_INVOKED:
        phase = p.get("phase")
        if phase == "intent":
            attempt = p.get("attempt", 1)
            status = S.STARTED
            message = f"Calling {_safe(p.get('tool'))}.{_safe(p.get('operation'))} (attempt {_safe(attempt, 4)})"
            retry = max(0, int(attempt) - 1) if isinstance(attempt, int) else None
        elif phase == "result":
            inv = p.get("invocation") or {}
            outcome = str(inv.get("outcome"))
            status = OUTCOME_STATUS.get(outcome, S.INFO)
            code = f" {_safe(inv.get('error_code'))}" if inv.get("error_code") else ""
            out = inv.get("output") if isinstance(inv.get("output"), dict) else None
            mode_tag = f" [{_safe(out['mode'], 16)}]" if out and out.get("mode") else ""
            detail = ""
            if out and out.get("mode"):
                snippet = out.get("stdout") or out.get("stderr") or out.get("command") or ""
                exit_str = f" exit={out['exit_code']}" if "exit_code" in out else ""
                detail = f"{exit_str} | {_safe(snippet, 120)}" if snippet else exit_str
            message = f"{_safe(inv.get('tool_name'))}.{_safe(inv.get('operation'))}{mode_tag} -> {_safe(outcome)}{code}{detail}"
            duration = _duration_ms(inv)
            attempt = inv.get("attempt")
            retry = max(0, attempt - 1) if isinstance(attempt, int) else None
            ids = inv.get("evidence_ids") or []
            evidence = ids[0] if ids else None
        else:
            status = S.INFO
            message = f"{_safe(phase)}: {_safe(p.get('tool'))}.{_safe(p.get('operation'))}"
    elif audit.event_type == AuditEventTypeEnum.STEP_FINISHED:
        step_status = str(p.get("status"))
        status = STEP_STATUS.get(step_status, S.INFO)
        code = f" ({_safe(p.get('error_code'))})" if p.get("error_code") else ""
        message = f"Step {step} finished: {_safe(step_status)}{code}"
        ids = p.get("evidence_ids") or []
        evidence = ids[-1] if ids else None
    elif audit.event_type == AuditEventTypeEnum.STEP_VERIFIED:
        verification = p.get("verification") or {}
        v_status = str(verification.get("status"))
        status = VERIFICATION_STATUS.get(v_status, S.INFO)
        message = f"Step {step} verification: {_safe(v_status)}"
        ids = verification.get("evidence_ids") or []
        evidence = ids[-1] if ids else None

    return EngineEvent(
        event_id=audit.event_id,
        tenant_id=audit.tenant_id,
        issue_id=audit.issue_id,
        agent=_safe(audit.actor) or "engine",
        event_type=audit.event_type.value,
        status=status,
        message=message[:500],
        step_number=step,
        duration_ms=duration,
        retry=retry,
        evidence_id=evidence,
        timestamp=audit.timestamp,
    )
