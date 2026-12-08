"""Tests for PR-16C: RoleLimits, Approval Invalidation/Escalation & Per-Env Autonomy Promotion."""

from datetime import datetime, timedelta
from fastapi.testclient import TestClient
import pytest

from api import AuthenticatedUser, GLOBAL_APPROVAL_MANAGER, GLOBAL_PLAN_REGISTRY, create_access_token, create_api_app
from approvals import (
    ApprovalEscalator,
    ApprovalManager,
    InsufficientClearanceError,
    RoleLimitExceededError,
    invalidate_on_change,
)
from autonomy import AutonomyScorecard, ModeRouter, PromotionDeniedError
from contracts.approval import ApprovalStatusEnum
from contracts.plan import ExecutionPlan, ExecutionStep
from contracts.policy import EnvironmentEnum, RiskLevelEnum
from contracts.sop import SOPReference
from orchestrator.state_graph import ExecutionModeEnum


def _sample_plan(issue_id: str = "INC-4001", risk: RiskLevelEnum = RiskLevelEnum.LEVEL_4_CRITICAL) -> ExecutionPlan:
    sop = SOPReference(
        sop_id="SOP-WIN-014",
        version="1.0.0",
        canonical_hash="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        title="Windows Print Spooler Service Recovery",
        tenant_id="tenant-northwind",
    )
    step = ExecutionStep(
        step_number=1,
        title="Restart Spooler",
        tool_name="winrm_jea",
        operation="restart_service",
        parameters={"name": "Spooler"},
        risk_level=risk,
        requires_approval=True,
    )
    return ExecutionPlan.create(issue_id=issue_id, sop=sop, steps=[step])


def test_role_limits_and_clearance_enforcement():
    mgr = ApprovalManager()
    assert mgr.is_execution_authorized("nonexistent-hash") is False
    l3_plan = _sample_plan("INC-4001", RiskLevelEnum.LEVEL_3_HIGH_MUTATION)
    req3 = mgr.create_request(l3_plan, requester_id="user-req", required_clearance="CONFIDENTIAL")

    # 1. Machine 'agent' and 'viewer' roles strictly blocked from approving
    with pytest.raises(RoleLimitExceededError, match="agent"):
        mgr.submit_approval(req3.request_id, "svc-agent", approver_roles=["agent"], approver_clearance="RESTRICTED")
    with pytest.raises(RoleLimitExceededError):
        mgr.submit_approval(req3.request_id, "user-view", approver_roles=["viewer"], approver_clearance="RESTRICTED")

    # 2. Clearance check: INTERNAL cannot approve CONFIDENTIAL request
    with pytest.raises(InsufficientClearanceError):
        mgr.submit_approval(req3.request_id, "op-bob", approver_roles=["operator"], approver_clearance="INTERNAL")

    # 3. 'operator' with CONFIDENTIAL approves Level 3
    rec3 = mgr.submit_approval(req3.request_id, "op-bob", approver_roles=["operator"], approver_clearance="CONFIDENTIAL")
    assert rec3.status == ApprovalStatusEnum.APPROVED

    # 4. 'operator' & 'process_owner' capped at Level 3 (blocked on Level 4)
    l4_plan = _sample_plan("INC-4002", RiskLevelEnum.LEVEL_4_CRITICAL)
    req4 = mgr.create_request(l4_plan, requester_id="user-req", required_clearance="RESTRICTED")
    with pytest.raises(RoleLimitExceededError):
        mgr.submit_approval(req4.request_id, "op-bob", approver_roles=["operator"], approver_clearance="RESTRICTED")
    with pytest.raises(RoleLimitExceededError):
        mgr.submit_approval(req4.request_id, "po-pat", approver_roles=["process_owner"], approver_clearance="RESTRICTED")

    # 5. 'lead_operator' + 'security_reviewer' both approved -> APPROVED
    rec4_a = mgr.submit_approval(req4.request_id, "lead-dan", approver_roles=["lead_operator"], approver_clearance="RESTRICTED")
    assert rec4_a.status == ApprovalStatusEnum.PENDING
    rec4_b = mgr.submit_approval(req4.request_id, "sec-sam", approver_roles=["security_reviewer"], approver_clearance="RESTRICTED")
    assert rec4_b.status == ApprovalStatusEnum.APPROVED


def test_api_blocks_agent_or_operator_on_level_4():
    GLOBAL_PLAN_REGISTRY.clear()
    GLOBAL_APPROVAL_MANAGER._requests.clear()
    GLOBAL_APPROVAL_MANAGER._records.clear()
    GLOBAL_APPROVAL_MANAGER._approver_lists.clear()

    l4_plan = _sample_plan("INC-4003", RiskLevelEnum.LEVEL_4_CRITICAL)
    GLOBAL_PLAN_REGISTRY.register_plan("INC-4003", l4_plan, "tenant-northwind", "user-req")
    client = TestClient(create_api_app())

    op_token = create_access_token(AuthenticatedUser(user_id="op-1", tenant_id="tenant-northwind", roles=["operator"], clearance=4))
    resp = client.post(
        "/api/v1/plans/INC-4003/approve",
        headers={"Authorization": f"Bearer {op_token}"},
        json={"plan_hash": l4_plan.plan_hash},
    )
    assert resp.status_code == 403
    assert "ROLE_LIMIT_EXCEEDED" in resp.json()["detail"]


def test_approval_auto_invalidation_and_escalation():
    mgr = ApprovalManager()
    assert mgr.is_execution_authorized("nonexistent-hash") is False
    plan = _sample_plan("INC-4010", RiskLevelEnum.LEVEL_3_HIGH_MUTATION)
    req = mgr.create_request(plan, requester_id="user-req")

    # 1. Escalation fires once after 30 minutes of waiting
    escalator = ApprovalEscalator(mgr, escalation_after_minutes=30, escalation_target="sre_oncall")
    early = escalator.scan_and_escalate(current_time=req.created_at + timedelta(minutes=10))
    assert early == []

    alerts = escalator.scan_and_escalate(current_time=req.created_at + timedelta(minutes=35))
    assert len(alerts) == 1
    assert alerts[0]["request_id"] == req.request_id
    assert alerts[0]["escalated_to"] == "sre_oncall"
    # No duplicate alert for the same pending request
    assert escalator.scan_and_escalate(current_time=req.created_at + timedelta(minutes=40)) == []

    # 2. Approve, then simulate endpoint state drift -> automatically INVALIDATED
    mgr.submit_approval(req.request_id, "lead-dan", approver_roles=["lead_operator"])
    assert mgr.is_execution_authorized(plan.plan_hash) is True

    invalidated = invalidate_on_change(mgr, old_plan_hash=plan.plan_hash, state_drifted=True)
    assert invalidated == [req.request_id]
    assert mgr.get_record(req.request_id).status == ApprovalStatusEnum.INVALIDATED
    assert mgr.is_execution_authorized(plan.plan_hash) is False


def test_per_environment_autonomy_and_two_approval_promotion():
    scorecard = AutonomyScorecard(qualification_threshold=10)
    router = ModeRouter(scorecard=scorecard, require_promotion=True)

    # Qualify 10 runs strictly in DEV
    for _ in range(10):
        scorecard.record_run("SOP-NET-006", success=True, mode=ExecutionModeEnum.SUPERVISED, environment=EnvironmentEnum.DEV)

    # DEV is eligible, PROD is untouched (0/10)
    assert scorecard.is_qualified_for_policy_mode("SOP-NET-006", EnvironmentEnum.DEV) is True
    assert scorecard.is_qualified_for_policy_mode("SOP-NET-006", EnvironmentEnum.PROD) is False

    # Even in DEV, require_promotion=True holds in SUPERVISED until 2-approver promotion
    mode_before, msg_before = router.resolve_mode("SOP-NET-006", ExecutionModeEnum.POLICY_BASED, environment=EnvironmentEnum.DEV)
    assert mode_before == ExecutionModeEnum.SUPERVISED
    assert "two-approval promotion" in msg_before

    # Promotion rejects PROD (unqualified), single approver, and operator role
    with pytest.raises(PromotionDeniedError, match="NOT_ELIGIBLE_FOR_PROMOTION"):
        scorecard.promote_to_policy_mode("SOP-NET-006", "lead-1", "sec-1", environment=EnvironmentEnum.PROD)
    with pytest.raises(PromotionDeniedError, match="TWO_APPROVERS"):
        scorecard.promote_to_policy_mode("SOP-NET-006", "lead-1", "lead-1", environment=EnvironmentEnum.DEV)
    with pytest.raises(RoleLimitExceededError):
        scorecard.promote_to_policy_mode(
            "SOP-NET-006", "op-1", "sec-1", environment=EnvironmentEnum.DEV,
            approver_1_roles=["operator"], approver_2_roles=["security_reviewer"],
        )

    # Two authorized distinct approvers promote DEV -> POLICY_BASED unlocked for DEV (still blocked for PROD)
    promoted = scorecard.promote_to_policy_mode(
        "SOP-NET-006", "lead-1", "sec-1", environment=EnvironmentEnum.DEV,
        approver_1_roles=["lead_operator"], approver_2_roles=["security_reviewer"],
    )
    assert promoted.is_promoted is True
    assert promoted.active_mode == ExecutionModeEnum.POLICY_BASED

    mode_dev, _ = router.resolve_mode("SOP-NET-006", ExecutionModeEnum.POLICY_BASED, environment=EnvironmentEnum.DEV)
    mode_prod, _ = router.resolve_mode("SOP-NET-006", ExecutionModeEnum.POLICY_BASED, environment=EnvironmentEnum.PROD)
    assert mode_dev == ExecutionModeEnum.POLICY_BASED
    assert mode_prod == ExecutionModeEnum.SUPERVISED

    # Failure in DEV immediately revokes qualification AND promotion
    demoted = scorecard.record_run("SOP-NET-006", success=False, mode=ExecutionModeEnum.POLICY_BASED, environment=EnvironmentEnum.DEV)
    assert demoted.consecutive_successes == 0
    assert demoted.is_qualified is False
    assert demoted.is_promoted is False
    assert demoted.active_mode == ExecutionModeEnum.SUPERVISED


def test_approval_engine_and_invalidation_edge_branches():
    """Cover missing approvers, missing request IDs, and no-op/multi-reason invalidation branches."""
    from approvals.engine import ApprovalNotFoundError, validate_approver_role_limits

    with pytest.raises(RoleLimitExceededError, match="no valid roles"):
        validate_approver_role_limits([], risk_level=3)

    mgr = ApprovalManager()
    assert mgr.is_execution_authorized("nonexistent-hash") is False
    with pytest.raises(ApprovalNotFoundError):
        mgr.submit_approval("REQ-NONEXISTENT", approver_id="op-2")
    with pytest.raises(ApprovalNotFoundError):
        mgr.reject_request("REQ-NONEXISTENT", rejecter_id="op-2", reason="Invalid")

    plan1 = _sample_plan("INC-4020", RiskLevelEnum.LEVEL_3_HIGH_MUTATION)
    req1 = mgr.create_request(plan1, requester_id="user-req")
    # No reason flags -> no-op
    assert invalidate_on_change(mgr, old_plan_hash=plan1.plan_hash) == []
    # Invalidate with non-matching hash alongside matching hash
    assert invalidate_on_change(mgr, old_plan_hash="other-hash", sop_changed=True) == []
    invalidated = invalidate_on_change(
        mgr, old_plan_hash=plan1.plan_hash, new_plan_hash="new-hash", sop_changed=True
    )
    assert invalidated == [req1.request_id]
    # Escalator skips already invalidated (non-PENDING) request
    assert ApprovalEscalator(mgr, escalation_after_minutes=0).scan_and_escalate() == []
