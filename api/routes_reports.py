"""Authenticated Run Report Endpoints (Module A10, PR-18)."""

from typing import Any, Dict
from fastapi import APIRouter, Depends, HTTPException, Path

from agents.a6_verification import RunSummarizer, decide_final_status
from api.auth import AuthenticatedUser, get_current_user, verify_tenant_access
from api.routes_controls import find_issue_tenant, get_engine_runtime, get_run_result
from api.routes_plans import GLOBAL_PLAN_REGISTRY
from contracts.audit import AuditEventTypeEnum
from contracts.verification import FinalStatusEnum, RunOutcome
from orchestrator.runtime import EngineRuntime

router = APIRouter(prefix="/reports", tags=["reports"])


@router.get("/{issue_id}")
async def get_run_report(
    issue_id: str = Path(..., pattern=r"^INC-\d{4,8}$"),
    user: AuthenticatedUser = Depends(get_current_user),
    rt: EngineRuntime = Depends(get_engine_runtime),
) -> Dict[str, Any]:
    owner = find_issue_tenant(rt, issue_id, user.tenant_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="ISSUE_NOT_FOUND")
    verify_tenant_access(user, owner)

    cached = get_run_result(user.tenant_id, issue_id)
    if cached is not None and cached.report is not None:
        return cached.report.model_dump(mode="json")

    events = rt.audit_store.events(user.tenant_id, issue_id)
    if events and events[-1].event_type == AuditEventTypeEnum.RUN_STOPPED \
            and events[-1].payload.get("recovered_after_restart") is True:
        received = next(
            (event for event in reversed(events) if event.event_type == AuditEventTypeEnum.ISSUE_RECEIVED),
            None,
        )
        current = [event for event in events if received is None or event.sequence_number >= received.sequence_number]
        recovery = current[-1]
        reasons = recovery.payload.get("reasons")
        if not isinstance(reasons, list) or not reasons:
            reasons = ["Engine restarted before the run reached a terminal state."]
        steps_total = recovery.payload.get("steps_total", 0)
        if not isinstance(steps_total, int) or steps_total < 0:
            steps_total = 0
        succeeded_steps = {
            event.payload.get("step_number")
            for event in current
            if event.event_type == AuditEventTypeEnum.STEP_FINISHED
            and not event.payload.get("is_rollback")
            and event.payload.get("status") in {"SUCCEEDED", "SKIPPED_ALREADY_DONE"}
            and isinstance(event.payload.get("step_number"), int)
        }
        verified_steps = {
            event.payload.get("step_number")
            for event in current
            if event.event_type == AuditEventTypeEnum.STEP_VERIFIED
            and not event.payload.get("is_rollback")
            and (event.payload.get("verification") or {}).get("status") == "PASSED"
            and isinstance(event.payload.get("step_number"), int)
        }
        evidence_ids = []
        for event in current:
            if event.event_type == AuditEventTypeEnum.STEP_FINISHED:
                evidence_ids.extend(event.payload.get("evidence_ids") or [])
            elif event.event_type == AuditEventTypeEnum.TOOL_INVOKED and event.payload.get("phase") == "result":
                invocation = event.payload.get("invocation") or {}
                evidence_ids.extend(invocation.get("evidence_ids") or [])
        outcome = RunOutcome(
            issue_id=issue_id,
            tenant_id=user.tenant_id,
            final_status=FinalStatusEnum.NEEDS_HUMAN_INTERVENTION,
            reasons=[str(reason) for reason in reasons],
            next_action=recovery.payload.get(
                "next_action",
                "Review the audit trail and verify the target state before starting another run.",
            ),
            escalate=True,
            steps_total=steps_total,
            steps_succeeded=min(steps_total, len(succeeded_steps)),
            steps_verified=min(steps_total, len(verified_steps)),
            evidence_ids=evidence_ids,
        )
        summary = RunSummarizer(None).summarize(outcome, None, [], [])
        report = rt.report_generator.build(outcome, None, [], [], summary.text, summary.generated_by)
        return report.model_dump(mode="json")

    plan_entry = GLOBAL_PLAN_REGISTRY.get_entry(issue_id)
    plan = plan_entry["plan"] if plan_entry and plan_entry["tenant_id"] == user.tenant_id else None
    outcome = decide_final_status(issue_id, user.tenant_id, plan, [], [], blocked_reason="REPORT_SNAPSHOT_BEFORE_EXECUTION")
    summary = RunSummarizer(None).summarize(outcome, plan, [], [])
    report = rt.report_generator.build(outcome, plan, [], [], summary.text, summary.generated_by)
    return report.model_dump(mode="json")
