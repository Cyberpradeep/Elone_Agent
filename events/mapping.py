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

    if audit.event_type == AuditEventTypeEnum.ISSUE_RECEIVED:
        if p.get("match_source") or p.get("prompt_injection_detected") or p.get("error"):
            matched = p.get("matched_sop")
            inj = bool(p.get("prompt_injection_detected"))
            status = S.BLOCKED if (inj or p.get("error")) else (S.SUCCEEDED if matched else S.WARNING)
            conf = f" {float(p['confidence']) * 100:.0f}%" if isinstance(p.get("confidence"), (int, float)) else ""
            ent = p.get("entities") or {}
            host_str = f" host={_safe(ent.get('hostname'), 32)}" if isinstance(ent, dict) and ent.get("hostname") else ""
            reason = p.get("error") or p.get("status_reason") or "no SOP match"
            message = (
                f"Intake [{_safe(p.get('match_source') or 'error', 20)}{conf}]: "
                f"{'matched ' + _safe(matched, 32) if matched else _safe(reason, 120)}{host_str}"
            )
            if isinstance(p.get("duration_ms"), int):
                duration = p["duration_ms"]
        elif p.get("raw_text_preview"):
            status = S.INFO
            message = f"Issue received [{_safe(p.get('source'), 16)}] ({_safe(p.get('priority'), 8)}): {_safe(p.get('raw_text_preview'), 120)}"
    elif audit.event_type == AuditEventTypeEnum.PLAN_GENERATED:
        if p.get("sop_id"):
            steps_n = p.get("steps_total")
            steps_str = f", {steps_n} steps" if isinstance(steps_n, int) else ""
            message = f"Plan generated for {_safe(p.get('sop_id'), 32)} v{_safe(p.get('version'), 16)}{steps_str}"
            if isinstance(p.get("duration_ms"), int):
                duration = p["duration_ms"]
    elif audit.event_type == AuditEventTypeEnum.POLICY_EVALUATED:
        if p.get("environment"):
            appr = f"{p.get('required_approver_count', 0)} approver(s)" if p.get("requires_human_approval") else "auto-allowed"
            message = (
                f"Policy [{_safe(p.get('environment'), 12)}]: overall risk L{_safe(p.get('overall_risk'), 4)}, "
                f"mode={_safe(p.get('effective_mode'), 20)}, gate={appr}"
            )
            if isinstance(p.get("duration_ms"), int):
                duration = p["duration_ms"]
    elif audit.event_type == AuditEventTypeEnum.APPROVAL_REQUESTED:
        if p.get("request_id"):
            message = (
                f"Approval requested ({_safe(p.get('request_id'), 20)}): "
                f"L{_safe(p.get('risk_level'), 4)} requires {_safe(p.get('required_approvers'), 4)} approver(s)"
            )
    elif audit.event_type == AuditEventTypeEnum.APPROVAL_GRANTED:
        roles = ", ".join(p.get("roles") or [])
        if roles:
            message = f"Approval granted by {_safe(audit.actor, 32)} ({_safe(roles, 48)})"
    elif audit.event_type == AuditEventTypeEnum.APPROVAL_REJECTED:
        if p.get("reason"):
            message = f"Approval rejected by {_safe(audit.actor, 32)}: {_safe(p.get('reason'), 120)}"
    elif audit.event_type == AuditEventTypeEnum.STEP_STARTED:
        status, message = S.STARTED, f"Step {step}: {_safe(p.get('tool'))}.{_safe(p.get('operation'))} started"
    elif audit.event_type == AuditEventTypeEnum.TOOL_INVOKED:
        phase = p.get("phase")
        if phase == "intent":
            attempt = p.get("attempt", 1)
            status = S.WARNING if isinstance(attempt, int) and attempt > 1 else S.STARTED
            retry_reason = f", prev={_safe(p.get('retry_reason'), 32)}" if p.get("retry_reason") else ""
            backoff = f", backoff={p['backoff_ms']} ms" if isinstance(p.get("backoff_ms"), int) else ""
            message = f"Calling {_safe(p.get('tool'))}.{_safe(p.get('operation'))} (attempt {_safe(attempt, 4)}{retry_reason}{backoff})"
            retry = max(0, int(attempt) - 1) if isinstance(attempt, int) else None
        elif phase == "intake":
            matched = p.get("matched_sop")
            inj = bool(p.get("prompt_injection_detected"))
            status = S.BLOCKED if inj else (S.SUCCEEDED if matched else S.WARNING)
            conf = f" {float(p['confidence']) * 100:.0f}%" if isinstance(p.get("confidence"), (int, float)) else ""
            ent = p.get("entities") or {}
            host_str = f" host={_safe(ent.get('hostname'), 32)}" if isinstance(ent, dict) and ent.get("hostname") else ""
            message = (
                f"Triage [{_safe(p.get('match_source'), 20)}{conf}]: "
                f"{'matched ' + _safe(matched, 32) if matched else _safe(p.get('status_reason'), 120)}{host_str}"
            )
            if isinstance(p.get("duration_ms"), int):
                duration = p["duration_ms"]
        elif phase == "discovery":
            blocked_r = p.get("blocked_reasons") or []
            status = S.WARNING if blocked_r else S.SUCCEEDED
            hosts = ", ".join(p.get("hosts") or []) or "none"
            message = (
                f"Discovery [{_safe(p.get('target_environment'), 12)}]: "
                f"{p.get('steps_ready', 0)}/{p.get('steps_total', 0)} ready, hosts=[{_safe(hosts, 60)}]"
            )
            if blocked_r:
                message += f" blocked={_safe(', '.join(blocked_r), 80)}"
            if isinstance(p.get("duration_ms"), int):
                duration = p["duration_ms"]
        elif phase == "locks":
            locks = p.get("locks") or []
            res_list = ", ".join(str(l.get("resource", "")) for l in locks if isinstance(l, dict))
            status = S.SUCCEEDED
            message = f"Resource locks acquired ({len(locks)}): {_safe(res_list, 100)}"
            if isinstance(p.get("duration_ms"), int):
                duration = p["duration_ms"]
        elif phase == "output_validation":
            decision = str(p.get("decision") or "CONTINUE")
            step_ok = bool(p.get("step_ok", True))
            status = S.SUCCEEDED if (step_ok and decision in ("CONTINUE", "STOP_RESOLVED")) else S.FAILED
            ext = p.get("extracted_variables") or {}
            var_str = ", ".join(f"{k}={v}" for k, v in list(ext.items())[:4]) if isinstance(ext, dict) and ext else ""
            var_part = f" | vars=[{_safe(var_str, 80)}]" if var_str else ""
            src = _safe(p.get("source") or "deterministic", 20)
            reason = _safe(p.get("reasoning") or "", 140)
            message = f"Validator [{src}] -> {decision}{var_part}: {reason}"
            if isinstance(p.get("duration_ms"), int):
                duration = p["duration_ms"]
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
            elif inv.get("error_message"):
                detail = f" — {_safe(inv.get('error_message'), 100)}"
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
        attempts = p.get("attempts")
        extra = ""
        if p.get("execute_if"):
            extra = f" — execute_if '{_safe(p.get('execute_if'), 80)}' = False"
        elif isinstance(attempts, int) and attempts > 1:
            extra = f" ({attempts} attempts, {attempts - 1} retries)"
        elif p.get("message"):
            extra = f" — {_safe(p.get('message'), 100)}"
        message = f"Step {step} finished: {_safe(step_status)}{code}{extra}"
        if isinstance(p.get("duration_ms"), int):
            duration = p["duration_ms"]
        if isinstance(attempts, int) and attempts > 1:
            retry = attempts - 1
        ids = p.get("evidence_ids") or []
        evidence = ids[-1] if ids else None
    elif audit.event_type == AuditEventTypeEnum.STEP_VERIFIED:
        verification = p.get("verification") or {}
        v_status = str(verification.get("status"))
        status = VERIFICATION_STATUS.get(v_status, S.INFO)
        summary = f" — {_safe(verification.get('summary'), 120)}" if verification.get("summary") else ""
        message = f"Step {step} verification: {_safe(v_status)}{summary}"
        ids = verification.get("evidence_ids") or []
        evidence = ids[-1] if ids else None
    elif audit.event_type in (AuditEventTypeEnum.RUN_COMPLETED, AuditEventTypeEnum.RUN_STOPPED):
        if p.get("final_status"):
            reasons = ", ".join(p.get("reasons") or [])
            steps_ex = p.get("steps_executed")
            steps_tot = p.get("steps_total")
            steps_part = f" ({steps_ex}/{steps_tot} steps)" if isinstance(steps_ex, int) and isinstance(steps_tot, int) else ""
            reason_part = f": {_safe(reasons, 120)}" if reasons else ""
            message = f"Run {audit.event_type.value.lower().split('_')[1]} [{_safe(p.get('final_status'), 24)}]{steps_part}{reason_part}"
        if isinstance(p.get("duration_ms"), int):
            duration = p["duration_ms"]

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
