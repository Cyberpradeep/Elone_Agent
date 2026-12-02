"""Console API for the Track B screens (B10).

Issue list, Tools tab, Audit tab (with Verify chain), agent monitor and
evidence. Login is required on every route; the tenant comes only from the
token. Another tenant's issue answers 404, so its existence is not revealed.
"""

from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Path

from api.auth import AuthenticatedUser, get_current_user
from api.console_services import ConsoleServices, IssueSummary, get_console_services
from api.routes_plans import GLOBAL_PLAN_REGISTRY

router = APIRouter(tags=["console"])

ISSUE = Path(..., pattern=r"^INC-\d{4,8}$")


def _issue_or_404(services: ConsoleServices, user: AuthenticatedUser, issue_id: str) -> IssueSummary:
    summary = services.issues.get(user.tenant_id, issue_id)
    if summary is None:
        raise HTTPException(status_code=404, detail="ISSUE_NOT_FOUND")
    return summary


@router.get("/issues")
async def list_issues(user: AuthenticatedUser = Depends(get_current_user),
                      services: ConsoleServices = Depends(get_console_services)) -> List[Dict[str, Any]]:
    return [s.model_dump(mode="json") for s in services.issues.list(user.tenant_id)]


@router.get("/issues/{issue_id}")
async def get_issue(issue_id: str = ISSUE, user: AuthenticatedUser = Depends(get_current_user),
                    services: ConsoleServices = Depends(get_console_services)) -> Dict[str, Any]:
    return _issue_or_404(services, user, issue_id).model_dump(mode="json")


@router.get("/tools")
async def tool_registry(user: AuthenticatedUser = Depends(get_current_user),
                        services: ConsoleServices = Depends(get_console_services)) -> List[Dict[str, Any]]:
    return services.registry.describe()


@router.get("/tools/required/{issue_id}")
async def tools_required(issue_id: str = ISSUE, user: AuthenticatedUser = Depends(get_current_user),
                         services: ConsoleServices = Depends(get_console_services)) -> List[Dict[str, Any]]:
    """The tools this issue's plan needs, and whether each is available right now."""
    _issue_or_404(services, user, issue_id)
    entry = GLOBAL_PLAN_REGISTRY.get_entry(issue_id)
    if not entry or entry["tenant_id"] != user.tenant_id:
        return []
    rows = []
    for step in entry["plan"].steps:
        access = services.registry.check_access(step.tool_name, step.operation)
        rows.append({
            "step_number": step.step_number,
            "tool_name": step.tool_name,
            "operation": step.operation,
            "status": access.status.value,
            "missing_scopes": access.missing_scopes,
            "message": access.message,
        })
    return rows


@router.get("/audit/{issue_id}/events")
async def audit_events(issue_id: str = ISSUE, user: AuthenticatedUser = Depends(get_current_user),
                       services: ConsoleServices = Depends(get_console_services)) -> List[Dict[str, Any]]:
    _issue_or_404(services, user, issue_id)
    return [e.model_dump(mode="json") for e in services.audit_store.events(user.tenant_id, issue_id)]


@router.post("/audit/{issue_id}/verify")
async def verify_audit_chain(issue_id: str = ISSUE, user: AuthenticatedUser = Depends(get_current_user),
                             services: ConsoleServices = Depends(get_console_services)) -> Dict[str, Any]:
    _issue_or_404(services, user, issue_id)
    return services.audit_store.verify_chain(user.tenant_id, issue_id).model_dump(mode="json")


@router.get("/monitor/{issue_id}/agents")
async def agent_monitor(issue_id: str = ISSUE, user: AuthenticatedUser = Depends(get_current_user),
                        services: ConsoleServices = Depends(get_console_services)) -> Dict[str, Any]:
    _issue_or_404(services, user, issue_id)
    rows = services.telemetry.snapshot(user.tenant_id, issue_id)
    return {
        "agents": [{**r.model_dump(mode="json"), "latency_ms_avg": r.latency_ms_avg} for r in rows],
        "totals": services.telemetry.run_totals(user.tenant_id, issue_id),
    }


@router.get("/evidence/{evidence_id}")
async def get_evidence(evidence_id: str = Path(..., pattern=r"^EVD-[a-f0-9]{8,16}$"),
                       user: AuthenticatedUser = Depends(get_current_user),
                       services: ConsoleServices = Depends(get_console_services)) -> Dict[str, Any]:
    evidence = services.evidence_store.get(evidence_id, user.tenant_id)
    if evidence is None:
        raise HTTPException(status_code=404, detail="EVIDENCE_NOT_FOUND")
    return evidence.model_dump(mode="json")
