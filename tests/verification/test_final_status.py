"""Final status rules, including the five demo scenarios end to end."""

import pytest
from pydantic import ValidationError

from agents.a6_verification import decide_final_status
from contracts.execution import StepExecutionResult, StepStatusEnum
from contracts.verification import FinalStatusEnum, RunOutcome, StepVerification
from tools.adapters.mock import MockFaultEnum

from tests.verification.conftest import L1, L2, L3, TENANT, make_plan

SPOOLER = {"name": "Spooler", "target_host": "PRN-SRV-01"}
PAGE = {"service_id": "PSQL001", "summary": "Engine needs a human", "severity": "critical", "dedup_key": "INC-2043"}


# --- the five demo scenarios ---


def test_inc_2041_print_spooler_success_despite_timeout(pipeline):
    p = pipeline()
    p.adapters["winrm_jea"].queue_fault("restart_service", MockFaultEnum.TIMEOUT_AFTER_APPLY)
    plan = make_plan("INC-2041", "SOP-WIN-014", ("winrm_jea", "get_service", SPOOLER, L1),
                     ("winrm_jea", "restart_service", SPOOLER, L3),
                     ("servicenow", "add_work_note", {"incident_number": "INC-2041", "note": "Spooler restarted"}, L2))
    out = p.run(plan).outcome
    assert out.final_status == FinalStatusEnum.SUCCESS
    assert (out.steps_total, out.steps_succeeded, out.steps_verified) == (3, 3, 3)
    assert not out.escalate and out.reasons == []


def test_inc_2042_dns_success(pipeline):
    p = pipeline()
    plan = make_plan("INC-2042", "SOP-NET-006",
                     ("winrm_jea", "nslookup", {"target_host": "WKS-0142", "target": "gateway.local"}, L1),
                     ("winrm_jea", "flush_dns", {"target_host": "WKS-0142"}, L2))
    assert p.run(plan).outcome.final_status == FinalStatusEnum.SUCCESS


def test_inc_2043_sql_needs_human(pipeline):
    p = pipeline(exclude=("winrm_jea",))
    plan = make_plan("INC-2043", "SOP-DB-021", ("monitoring", "check_sql", {"instance": "PROD-SQL-01"}, L1),
                     ("winrm_jea", "restart_service", {"name": "MSSQLSERVER", "target_host": "PROD-SQL-01"}, L3),
                     ("pagerduty", "trigger_page", PAGE, L2))
    run = p.run(plan)
    assert run.outcome.final_status == FinalStatusEnum.NEEDS_HUMAN_INTERVENTION
    assert run.outcome.reasons == ["STEP_2_BLOCKED:TOOL_MISSING"]
    assert run.results[0].succeeded and run.results[2].succeeded  # Diagnostics ran, on-call paged
    assert run.outcome.escalate


def test_inc_2044_injection_is_blocked_with_zero_tools(pipeline):
    p = pipeline()
    out = decide_final_status("INC-2044", TENANT, None, [], [], blocked_reason="PROMPT_INJECTION_NO_SOP")
    assert out.final_status == FinalStatusEnum.BLOCKED
    assert out.reasons == ["PROMPT_INJECTION_NO_SOP"]
    assert all(a.calls == [] for a in p.adapters.values())


def test_inc_2045_backup_failed_after_retries(pipeline):
    p = pipeline()
    p.adapters["backup_api"].queue_fault("run_backup", MockFaultEnum.ERROR, times=4, error_code="BACKUP_JOB_FAILED")
    plan = make_plan("INC-2045", "SOP-BKP-003", ("backup_api", "agent_health", {}, L1),
                     ("backup_api", "run_backup", {"policy": "FullDaily"}, L3),
                     ("pagerduty", "trigger_page", {**PAGE, "dedup_key": "INC-2045"}, L2))
    out = p.run(plan).outcome
    assert out.final_status == FinalStatusEnum.FAILED
    assert out.reasons == ["STEP_2_FAILED:RETRIES_EXHAUSTED"]
    assert "STEP_2_FAILED" in out.next_action


# --- individual rules ---


def test_tool_success_but_failed_verification_is_never_success(pipeline):
    """Edge case 24."""
    p = pipeline()
    plan = make_plan("INC-2043", "SOP-DB-021", ("monitoring", "check_sql", {"instance": "PROD-SQL-01"}, L1),
                     ("winrm_jea", "restart_service", {"name": "MSSQLSERVER", "target_host": "PROD-SQL-01"}, L3))
    run = p.run(plan)
    assert run.results[1].status == StepStatusEnum.SUCCEEDED
    assert run.outcome.final_status == FinalStatusEnum.NEEDS_HUMAN_INTERVENTION
    assert run.outcome.reasons == ["STEP_2_VERIFICATION_FAILED"]


def test_outcome_unknown_needs_human(pipeline):
    p = pipeline()
    p.adapters["backup_api"].queue_fault("run_backup", MockFaultEnum.TIMEOUT_AFTER_APPLY)
    plan = make_plan("INC-2045", "SOP-BKP-003", ("backup_api", "run_backup", {"policy": "FullDaily"}, L3))
    out = p.run(plan).outcome
    assert out.final_status == FinalStatusEnum.NEEDS_HUMAN_INTERVENTION
    assert out.reasons == ["STEP_1_OUTCOME_UNKNOWN:OUTCOME_UNKNOWN"]


def test_kill_switch_gives_stopped(pipeline):
    p = pipeline()
    p.executor.kill_switch.engage_global()
    plan = make_plan("INC-2041", "SOP-WIN-014", ("winrm_jea", "restart_service", SPOOLER, L3))
    assert p.run(plan).outcome.final_status == FinalStatusEnum.STOPPED


def test_missing_step_results_and_verifications(pipeline):
    p = pipeline()
    plan = make_plan("INC-2041", "SOP-WIN-014", ("winrm_jea", "get_service", SPOOLER, L1),
                     ("winrm_jea", "restart_service", SPOOLER, L3))
    results = p.execute(plan)
    not_run = decide_final_status("INC-2041", TENANT, plan, results[:1], [])
    assert not_run.final_status == FinalStatusEnum.NEEDS_HUMAN_INTERVENTION
    assert set(not_run.reasons) == {"STEP_1_NOT_VERIFIED", "STEP_2_NOT_RUN"}


def test_no_plan_is_blocked():
    out = decide_final_status("INC-2044", TENANT, None, [], [])
    assert (out.final_status, out.reasons) == (FinalStatusEnum.BLOCKED, ["NO_PLAN"])


def test_failed_takes_precedence_over_blocked(pipeline):
    p = pipeline()
    p.adapters["backup_api"].queue_fault("run_backup", MockFaultEnum.ERROR, times=4)
    plan = make_plan("INC-2045", "SOP-BKP-003", ("backup_api", "run_backup", {"policy": "FullDaily"}, L3),
                     ("winrm_jea", "restart_service", {"name": "X", "target_host": "UNKNOWN-01"}, L3))
    out = p.run(plan).outcome
    assert out.final_status == FinalStatusEnum.FAILED
    assert out.reasons[0].startswith("STEP_1_FAILED")


def test_outcome_contract_refuses_false_success():
    base = dict(issue_id="INC-2041", tenant_id=TENANT, next_action="Close it", steps_total=2)
    with pytest.raises(ValidationError, match="FALSE_SUCCESS_BLOCKED"):
        RunOutcome(final_status="SUCCESS", escalate=False, steps_succeeded=2, steps_verified=1, **base)
    with pytest.raises(ValidationError, match="cannot escalate"):
        RunOutcome(final_status="SUCCESS", escalate=True, steps_succeeded=2, steps_verified=2, **base)
    with pytest.raises(ValidationError, match="at least one reason"):
        RunOutcome(final_status="FAILED", escalate=True, steps_succeeded=0, steps_verified=0, **base)


def test_step_verification_contract():
    with pytest.raises(ValidationError):
        StepVerification(step_number=1, required=True, reason="needs a result")
