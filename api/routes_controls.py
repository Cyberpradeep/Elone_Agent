"""Authenticated Run Controls & Kill Switch Endpoints (Module A10, PR-18)."""

import logging
import threading
from typing import Any, Dict, Optional, Set, Tuple
from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from api.auth import AuthenticatedUser, get_current_user, verify_tenant_access
from api.routes_approvals import GLOBAL_APPROVAL_MANAGER
from api.routes_plans import GLOBAL_PLAN_REGISTRY
from approvals import invalidate_requests_for_plan
from autonomy.modes import UnqualifiedAutonomyError
from contracts.audit import AuditEventTypeEnum
from contracts.issue import IssuePriorityEnum, IssueSourceEnum
from contracts.policy import EnvironmentEnum
from contracts.state import EngineStateEnum
from orchestrator.runtime import EngineRunResult, EngineRuntime
from orchestrator.state_graph import ExecutionModeEnum

router = APIRouter(tags=["controls"])
ISSUE_PATH = Path(..., pattern=r"^INC-\d{4,8}$")
START_ROLES: Set[str] = {"operator", "lead_operator", "process_owner", "security_reviewer", "security_architect", "admin"}
KILL_ROLES: Set[str] = {"lead_operator", "security_reviewer", "security_architect", "admin"}

_LOCK = threading.Lock()
_RUNTIME: Optional[EngineRuntime] = None
_RUN_RESULTS: Dict[Tuple[str, str], EngineRunResult] = {}
_ACTIVE_RESUMES: Set[Tuple[str, str]] = set()
_logger = logging.getLogger("api.controls")


def configure_engine_runtime(runtime: Optional[EngineRuntime]) -> None:
    """Bind or clear the active EngineRuntime used by API control, report, and autonomy routes."""
    global _RUNTIME
    with _LOCK:
        _RUNTIME = runtime
        _RUN_RESULTS.clear()
        _ACTIVE_RESUMES.clear()


def get_engine_runtime() -> EngineRuntime:
    if _RUNTIME is None:
        raise HTTPException(status_code=503, detail="ENGINE_RUNTIME_NOT_CONFIGURED")
    return _RUNTIME


def get_run_result(tenant_id: str, issue_id: str) -> Optional[EngineRunResult]:
    with _LOCK:
        return _RUN_RESULTS.get((tenant_id, issue_id))


def find_issue_tenant(rt: EngineRuntime, issue_id: str, preferred_tenant: str) -> Optional[str]:
    if get_run_result(preferred_tenant, issue_id) or rt.issues.get(preferred_tenant, issue_id):
        return preferred_tenant
    with _LOCK:
        for t_id, i_id in _RUN_RESULTS:
            if i_id == issue_id:
                return t_id
    for t_id, i_id in list(rt.issues._issues.keys()):
        if i_id == issue_id:
            return t_id
    return None


def _ensure_owner(rt: EngineRuntime, user: AuthenticatedUser, issue_id: str) -> None:
    owner = find_issue_tenant(rt, issue_id, user.tenant_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="ISSUE_NOT_FOUND")
    verify_tenant_access(user, owner)


def _require_role_clearance(user: AuthenticatedUser, allowed: Set[str], min_clearance: int, code: str) -> None:
    if user.clearance < min_clearance or not (set(user.roles) & allowed):
        raise HTTPException(status_code=403, detail=f"{code}: Role or clearance not authorized")


def _serialize_result(res: EngineRunResult) -> Dict[str, Any]:
    return {
        "run_id": res.run_id, "issue_id": res.issue_id, "tenant_id": res.tenant_id,
        "workflow_state": res.workflow_state.value, "effective_mode": res.effective_mode.value,
        "environment": res.environment.value, "sop_id": res.plan.sop.sop_id if res.plan else None,
        "plan_hash": res.plan.plan_hash if res.plan else None,
        "approval_request": res.approval_request.model_dump(mode="json") if res.approval_request else None,
        "outcome": res.outcome.model_dump(mode="json") if res.outcome else None,
        "report": res.report.model_dump(mode="json") if res.report else None,
        "blocked_reason": res.blocked_reason,
    }


class StartRunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    raw_text: str = Field(..., min_length=3)
    priority: IssuePriorityEnum = IssuePriorityEnum.P3_MEDIUM
    source: IssueSourceEnum = IssueSourceEnum.MANUAL
    requested_mode: ExecutionModeEnum = ExecutionModeEnum.SUPERVISED
    customer_email: Optional[str] = None


class ModeSwitchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: ExecutionModeEnum
    sop_id: Optional[str] = None
    environment: EnvironmentEnum = EnvironmentEnum.DEV


class KillSwitchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issue_id: Optional[str] = None
    reason: str = "Emergency operator halt"


@router.post("/runs/{issue_id}/start")
async def start_run(body: StartRunBody, issue_id: str = ISSUE_PATH, user: AuthenticatedUser = Depends(get_current_user), rt: EngineRuntime = Depends(get_engine_runtime)) -> Dict[str, Any]:
    _require_role_clearance(user, START_ROLES, 2, "START_FORBIDDEN")
    existing = find_issue_tenant(rt, issue_id, user.tenant_id)
    if existing and existing != user.tenant_id:
        verify_tenant_access(user, existing)
    try:
        res = await run_in_threadpool(
            rt.start_run,
            issue_id=issue_id, tenant_id=user.tenant_id, raw_text=body.raw_text, priority=body.priority,
            source=body.source, customer_email=body.customer_email, requested_mode=body.requested_mode,
            requester_id=user.user_id, requester_clearance=user.clearance,
        )
    except UnqualifiedAutonomyError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    with _LOCK:
        _RUN_RESULTS[(user.tenant_id, issue_id)] = res
    return _serialize_result(res)


@router.post("/runs/{issue_id}/mode")
async def switch_run_mode(body: ModeSwitchBody, issue_id: str = ISSUE_PATH, user: AuthenticatedUser = Depends(get_current_user), rt: EngineRuntime = Depends(get_engine_runtime)) -> Dict[str, Any]:
    _require_role_clearance(user, START_ROLES, 2, "MODE_CHANGE_FORBIDDEN")
    _ensure_owner(rt, user, issue_id)
    prev = get_run_result(user.tenant_id, issue_id)
    summary = rt.issues.get(user.tenant_id, issue_id)
    sop_id = body.sop_id or (prev.plan.sop.sop_id if prev and prev.plan else (summary.sop_id if summary and summary.sop_id else "SOP-GEN-000"))
    env = prev.environment if prev else body.environment
    try:
        effective, reason = rt.mode_router.resolve_mode(sop_id, body.mode, env)
    except UnqualifiedAutonomyError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    ctx = rt._runs.get((user.tenant_id, issue_id))
    if ctx is not None:
        ctx.effective_mode = effective
    rt.issues.update(user.tenant_id, issue_id, mode=effective.value)
    return {"issue_id": issue_id, "sop_id": sop_id, "environment": env.value, "effective_mode": effective.value, "reason": reason}


@router.post("/runs/{issue_id}/pause")
async def pause_run(issue_id: str = ISSUE_PATH, user: AuthenticatedUser = Depends(get_current_user), rt: EngineRuntime = Depends(get_engine_runtime)) -> Dict[str, Any]:
    _ensure_owner(rt, user, issue_id)
    rt.pause_controller.pause(f"{user.tenant_id}:{issue_id}")
    rt.issues.update(user.tenant_id, issue_id, state="PAUSED")
    return {"issue_id": issue_id, "state": "PAUSED"}


@router.post("/runs/{issue_id}/resume")
async def resume_run(
    issue_id: str = ISSUE_PATH,
    background: bool = Query(default=False),
    user: AuthenticatedUser = Depends(get_current_user),
    rt: EngineRuntime = Depends(get_engine_runtime),
) -> Dict[str, Any]:
    _ensure_owner(rt, user, issue_id)
    ctx = rt._runs.get((user.tenant_id, issue_id))
    if ctx is None:
        raise HTTPException(status_code=409, detail="NO_ACTIVE_RUN_CONTEXT")
    if ctx.approval_request is not None:
        from contracts.approval import ApprovalStatusEnum
        req_id = ctx.approval_request.request_id
        rec = rt.approval_manager.get_record(req_id) or GLOBAL_APPROVAL_MANAGER.get_record(req_id)
        if not rec or rec.status != ApprovalStatusEnum.APPROVED:
            raise HTTPException(status_code=409, detail="APPROVAL_REQUIRED_BEFORE_RESUME")
    key = (user.tenant_id, issue_id)
    if background:
        with _LOCK:
            if key in _ACTIVE_RESUMES:
                return {"issue_id": issue_id, "workflow_state": EngineStateEnum.EXECUTING.value, "started": False}
            _ACTIVE_RESUMES.add(key)
        rt.issues.update(user.tenant_id, issue_id, state=EngineStateEnum.EXECUTING.value)

        def _run_bg() -> None:
            try:
                res = rt.resume_paused(issue_id, user.tenant_id)
                with _LOCK:
                    _RUN_RESULTS[key] = res
            except Exception:
                _logger.exception("Background resume failed for %s", issue_id)
            finally:
                with _LOCK:
                    _ACTIVE_RESUMES.discard(key)

        threading.Thread(target=_run_bg, name=f"resume-{issue_id}", daemon=True).start()
        return {"issue_id": issue_id, "workflow_state": EngineStateEnum.EXECUTING.value, "started": True}

    res = await run_in_threadpool(rt.resume_paused, issue_id, user.tenant_id)
    with _LOCK:
        _RUN_RESULTS[key] = res
    return _serialize_result(res)


def _halt_issue(rt: EngineRuntime, user: AuthenticatedUser, issue_id: str, state: EngineStateEnum, reason: str, *, kill: bool = False) -> Dict[str, Any]:
    _ensure_owner(rt, user, issue_id)
    if kill:
        rt.kill_switch.engage_thread(issue_id)
    rt.audit_store.record(AuditEventTypeEnum.RUN_STOPPED, issue_id, user.tenant_id, user.user_id, {"reason": reason})
    rt.issues.update(user.tenant_id, issue_id, state=state.value)
    return {"issue_id": issue_id, "state": state.value}


@router.post("/runs/{issue_id}/cancel")
async def cancel_run(issue_id: str = ISSUE_PATH, user: AuthenticatedUser = Depends(get_current_user), rt: EngineRuntime = Depends(get_engine_runtime)) -> Dict[str, Any]:
    return _halt_issue(rt, user, issue_id, EngineStateEnum.STOPPED_KILL_SWITCH, "CANCELLED_BY_OPERATOR", kill=True)


@router.post("/runs/{issue_id}/request-human")
async def request_human(issue_id: str = ISSUE_PATH, user: AuthenticatedUser = Depends(get_current_user), rt: EngineRuntime = Depends(get_engine_runtime)) -> Dict[str, Any]:
    return _halt_issue(rt, user, issue_id, EngineStateEnum.NEEDS_HUMAN, "HUMAN_HANDOVER_REQUESTED")


@router.post("/runs/{issue_id}/reset")
async def reset_run(issue_id: str = ISSUE_PATH, user: AuthenticatedUser = Depends(get_current_user), rt: EngineRuntime = Depends(get_engine_runtime)) -> Dict[str, Any]:
    _ensure_owner(rt, user, issue_id)
    rt.kill_switch.disengage_thread(issue_id)
    rt.pause_controller.resume(f"{user.tenant_id}:{issue_id}")
    rt.pause_controller.resume(issue_id)
    ctx = rt._runs.pop((user.tenant_id, issue_id), None)
    with _LOCK:
        _RUN_RESULTS.pop((user.tenant_id, issue_id), None)
    entry = GLOBAL_PLAN_REGISTRY._store.pop(issue_id, None)
    old_hash = ctx.plan.plan_hash if ctx is not None else (entry["plan"].plan_hash if entry else None)
    if old_hash:
        invalidate_requests_for_plan(rt.approval_manager, old_hash, reason="Issue reset by operator")
        if rt.approval_manager is not GLOBAL_APPROVAL_MANAGER:
            invalidate_requests_for_plan(GLOBAL_APPROVAL_MANAGER, old_hash, reason="Issue reset by operator")
    rt.issues.update(user.tenant_id, issue_id, state=EngineStateEnum.RECEIVED.value, steps_done=0)
    return {"issue_id": issue_id, "state": "RESET"}


@router.get("/kill-switch/status")
async def get_kill_switch_status(
    issue_id: Optional[str] = Query(default=None, pattern=r"^INC-\d{4,8}$"),
    user: AuthenticatedUser = Depends(get_current_user),
    rt: EngineRuntime = Depends(get_engine_runtime),
) -> Dict[str, Any]:
    """Return synchronized global (and optional per-issue) kill-switch state."""
    global_engaged = rt.kill_switch.is_global_engaged()
    thread_engaged = bool(
        issue_id
        and (
            rt.kill_switch.is_thread_stopped(issue_id)
            or rt.kill_switch.is_thread_stopped(f"{user.tenant_id}:{issue_id}")
        )
    )
    return {
        "engaged": global_engaged or thread_engaged,
        "global_engaged": global_engaged,
        "thread_engaged": thread_engaged,
        "issue_id": issue_id,
    }


@router.post("/kill-switch/engage")
async def engage_kill_switch(body: KillSwitchBody = KillSwitchBody(), user: AuthenticatedUser = Depends(get_current_user), rt: EngineRuntime = Depends(get_engine_runtime)) -> Dict[str, Any]:
    _require_role_clearance(user, KILL_ROLES, 3, "KILL_SWITCH_FORBIDDEN")
    if body.issue_id:
        rt.kill_switch.engage_thread(body.issue_id)
    else:
        rt.kill_switch.engage_global()
    return {"engaged": True, "scope": body.issue_id or "GLOBAL", "reason": body.reason}


@router.post("/kill-switch/disengage")
async def disengage_kill_switch(body: KillSwitchBody = KillSwitchBody(), user: AuthenticatedUser = Depends(get_current_user), rt: EngineRuntime = Depends(get_engine_runtime)) -> Dict[str, Any]:
    _require_role_clearance(user, KILL_ROLES, 3, "KILL_SWITCH_FORBIDDEN")
    if body.issue_id:
        rt.kill_switch.disengage_thread(body.issue_id)
    else:
        rt.kill_switch.disengage_global()
    return {"engaged": False, "scope": body.issue_id or "GLOBAL"}
