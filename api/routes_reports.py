"""Authenticated Run Report Endpoints (Module A10, PR-18)."""

from typing import Any, Dict
from fastapi import APIRouter, Depends, HTTPException, Path

from agents.a6_verification import RunSummarizer, decide_final_status
from api.auth import AuthenticatedUser, get_current_user, verify_tenant_access
from api.routes_controls import find_issue_tenant, get_engine_runtime, get_run_result
from api.routes_plans import GLOBAL_PLAN_REGISTRY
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

    plan_entry = GLOBAL_PLAN_REGISTRY.get_entry(issue_id)
    plan = plan_entry["plan"] if plan_entry and plan_entry["tenant_id"] == user.tenant_id else None
    outcome = decide_final_status(issue_id, user.tenant_id, plan, [], [], blocked_reason="REPORT_SNAPSHOT_BEFORE_EXECUTION")
    summary = RunSummarizer(None).summarize(outcome, plan, [], [])
    report = rt.report_generator.build(outcome, plan, [], [], summary.text, summary.generated_by)
    return report.model_dump(mode="json")
