"""Governance Hub Outage & Revocation Drills (Work Plan Page 12, PR-21)."""

from contracts.policy import EnvironmentEnum
from contracts.state import EngineStateEnum
from contracts.verification import FinalStatusEnum
from hub_client.client import HubClient
from hub_client.mock_hub import MockHubService
from orchestrator.kill_switch import KillSwitch
from orchestrator.lifecycle import PauseController
from orchestrator.pre_step_guard import verify_pre_step_guard
from orchestrator.runtime import EngineRuntime
from tools.adapters.mock import build_mock_registry

TENANT = "tenant-northwind"


def test_hub_down_at_intake_blocks_new_run_with_zero_mutations():
    hub = MockHubService()
    hub.set_outage(True)
    rt = EngineRuntime(hub_service=hub, kill_switch=KillSwitch(), pause_controller=PauseController())

    res = rt.start_run(
        issue_id="INC-2041",
        tenant_id=TENANT,
        raw_text="Print spooler stopped on PRN-SRV-01.",
        customer_email="op@northwind.com",
    )
    assert res.workflow_state == EngineStateEnum.STOPPED_SECURITY_BLOCKED
    assert res.step_results == []
    assert "INTAKE_FAILED" in (res.blocked_reason or "")
    assert res.report.audit_chain_valid is True


def test_hub_down_mid_run_before_mutation_halts_fail_closed_zero_mutations():
    hub = MockHubService()
    registry, adapters = build_mock_registry(hang_seconds=0.01)
    rt = EngineRuntime(
        hub_service=hub,
        registry=registry,
        kill_switch=KillSwitch(),
        pause_controller=PauseController(),
    )

    paused = rt.start_run(
        issue_id="INC-2041",
        tenant_id=TENANT,
        raw_text="Print spooler stopped on PRN-SRV-01.",
        customer_email="op@northwind.com",
    )
    assert paused.workflow_state == EngineStateEnum.AWAITING_APPROVAL
    assert paused.environment == EnvironmentEnum.TEST

    # Governance Hub goes completely offline after approval grant, right before mutation step 2
    hub.set_outage(True)
    halted = rt.approve_and_resume("INC-2041", TENANT, approver_id="op.1", approver_roles=["operator"])

    assert halted.workflow_state == EngineStateEnum.STOPPED_SECURITY_BLOCKED
    assert halted.outcome.final_status == FinalStatusEnum.BLOCKED
    assert "PRE_STEP_GUARD_FAILED" in (halted.blocked_reason or "")
    # Step 1 (read-only) ran; Step 2 (restart_service mutation) was blocked cleanly!
    assert len(halted.step_results) == 1
    assert adapters["winrm_jea"].hosts["prn-srv-01"]["services"]["spooler"]["status"] == "STOPPED"
    assert halted.report.audit_chain_valid is True


def test_live_hub_client_503_and_timeout_fail_closed_in_pre_step_guard():
    client_503 = HubClient(transport=lambda m, p, h, b: (503, {"error": "Service Unavailable"}))
    g1 = verify_pre_step_guard("SOP-WIN-014", "a" * 64, hub_service=client_503)
    assert g1.passed is False

    def _timeout(m, p, h, b):
        raise TimeoutError("Hub connection timed out")

    client_to = HubClient(transport=_timeout)
    g2 = verify_pre_step_guard("SOP-WIN-014", "a" * 64, hub_service=client_to)
    assert g2.passed is False
