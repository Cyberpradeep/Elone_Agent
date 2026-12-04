"""Authenticated Autonomy Scorecard & Promotion Endpoints (Module A9/A10, PR-18)."""

import threading
from typing import Any, Dict, List, Tuple
from fastapi import APIRouter, Depends, HTTPException

from api.auth import AuthenticatedUser, get_current_user
from api.routes_controls import get_engine_runtime
from approvals.engine import RoleLimitExceededError, validate_approver_role_limits
from autonomy.scorecard import PromotionDeniedError
from contracts.policy import EnvironmentEnum, RiskLevelEnum
from orchestrator.runtime import EngineRuntime

router = APIRouter(prefix="/autonomy", tags=["autonomy"])
_PROMO_LOCK = threading.Lock()
_PENDING_VOTES: Dict[Tuple[str, str, str], Tuple[str, List[str]]] = {}


def clear_pending_promotions() -> None:
    with _PROMO_LOCK:
        _PENDING_VOTES.clear()


@router.get("/scorecards")
async def list_autonomy_scorecards(
    user: AuthenticatedUser = Depends(get_current_user),
    rt: EngineRuntime = Depends(get_engine_runtime),
) -> Dict[str, Any]:
    records = rt.scorecard.list_scorecards()
    return {
        "qualification_threshold": rt.scorecard.qualification_threshold,
        "scorecards": [r.model_dump(mode="json") for r in records],
    }


@router.post("/{sop_id}/{env}/promote")
async def promote_autonomy_mode(
    sop_id: str,
    env: EnvironmentEnum,
    user: AuthenticatedUser = Depends(get_current_user),
    rt: EngineRuntime = Depends(get_engine_runtime),
) -> Dict[str, Any]:
    try:
        validate_approver_role_limits(user.roles, RiskLevelEnum.LEVEL_4_CRITICAL)
    except RoleLimitExceededError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    key = (user.tenant_id, sop_id, env.value)
    with _PROMO_LOCK:
        first = _PENDING_VOTES.get(key)
        if first is None:
            _PENDING_VOTES[key] = (user.user_id, list(user.roles))
            return {"status": "PENDING_SECOND_APPROVER", "sop_id": sop_id, "environment": env.value, "first_approver": user.user_id}
        first_id, first_roles = first
        if first_id == user.user_id:
            raise HTTPException(status_code=403, detail="PROMOTION_REQUIRES_TWO_DISTINCT_APPROVERS")

    try:
        record = rt.scorecard.promote_to_policy_mode(
            sop_id, first_id, user.user_id, environment=env,
            approver_1_roles=first_roles, approver_2_roles=list(user.roles),
        )
    except PromotionDeniedError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    with _PROMO_LOCK:
        _PENDING_VOTES.pop(key, None)
    return {"status": "PROMOTED", "scorecard": record.model_dump(mode="json")}
