"""Step executor (A5): pre-checks, retries, unknown outcomes, audit, evidence and credentials."""

from datetime import datetime, timedelta

import pytest

from agents.a5_execution import ChangeFreezeCalendar, FreezeWindow, InMemoryAuditSink, StateProbe, StepContext
from agents.a5_execution.audit_sink import AuditUnavailableError
from contracts.audit import AuditEventTypeEnum
from contracts.execution import REDACTED, EvidenceKindEnum, InvocationOutcomeEnum, StepStatusEnum
from tools.adapters.mock import MockFaultEnum
from tools.credentials import CredentialBinding, CredentialBroker, InMemorySecretSource

from tests.execution.conftest import L1, L2, L3, SPOOLER, make_plan

READ_PLAN = make_plan("INC-2041", ("winrm_jea", "get_service", SPOOLER, L1))
RESTART_PLAN = make_plan("INC-2041", ("winrm_jea", "restart_service", SPOOLER, L3))
BACKUP_PLAN = make_plan("INC-2045", ("backup_api", "run_backup", {"policy": "FullDaily"}, L3), sop_id="SOP-BKP-003")
FLUSH_PLAN = make_plan("INC-2042", ("winrm_jea", "flush_dns", {"target_host": "WKS-0142"}, L2), sop_id="SOP-NET-006")
SQL_PLAN = make_plan(
    "INC-2043",
    ("monitoring", "check_sql", {"instance": "PROD-SQL-01"}, L1),
    ("winrm_jea", "restart_service", {"name": "MSSQLSERVER", "target_host": "PROD-SQL-01"}, L3),
    sop_id="SOP-DB-021",
)


def _restart_calls(e):
    return [c for c in e.adapters["winrm_jea"].calls if c["operation"] == "restart_service"]


def _event_types(e):
    return [ev.event_type for ev in e.audit.events]


# --- basic success, audit and evidence ---


def test_read_step_succeeds_with_audit_and_evidence(env):
    e = env()
    res = e.executor.execute_step(e.ctx(READ_PLAN))
    assert res.status == StepStatusEnum.SUCCEEDED
    assert res.output["status"] == "STOPPED"
    assert res.attempts == 1
    assert res.invocations[0].evidence_ids == [res.evidence[0].evidence_id]
    assert res.evidence[0].kind == EvidenceKindEnum.TOOL_OUTPUT
    assert _event_types(e) == [AuditEventTypeEnum.STEP_STARTED, AuditEventTypeEnum.TOOL_INVOKED,
                               AuditEventTypeEnum.TOOL_INVOKED, AuditEventTypeEnum.STEP_FINISHED]
    assert e.audit.verify_chain()


def test_restart_succeeds_after_pre_state_check(env):
    e = env()
    res = e.executor.execute_step(e.ctx(RESTART_PLAN))
    assert res.status == StepStatusEnum.SUCCEEDED
    assert res.output == {"name": "Spooler", "previous_status": "STOPPED", "status": "RUNNING"}
    assert [ev.kind for ev in res.evidence] == [EvidenceKindEnum.PRE_STATE, EvidenceKindEnum.TOOL_OUTPUT]


# --- INC-2041 and edge case 8 ---


def test_inc_2041_timeout_is_confirmed_by_state_check_and_not_repeated(env):
    e = env()
    e.adapters["winrm_jea"].queue_fault("restart_service", MockFaultEnum.TIMEOUT_AFTER_APPLY)
    res = e.executor.execute_step(e.ctx(RESTART_PLAN))
    assert res.status == StepStatusEnum.SUCCEEDED
    assert "confirmed the change took effect" in res.message
    assert len(_restart_calls(e)) == 1  # No second restart
    assert res.invocations[0].outcome == InvocationOutcomeEnum.TIMEOUT_UNKNOWN
    assert [ev.kind for ev in res.evidence] == [EvidenceKindEnum.PRE_STATE, EvidenceKindEnum.ERROR,
                                                EvidenceKindEnum.POST_STATE]


def test_timeout_without_effect_is_retried_safely_with_same_idempotency_key(env):
    e = env()
    e.adapters["winrm_jea"].queue_fault("restart_service", MockFaultEnum.TIMEOUT_BEFORE_APPLY)
    res = e.executor.execute_step(e.ctx(RESTART_PLAN))
    assert res.status == StepStatusEnum.SUCCEEDED
    assert res.attempts == 2
    assert res.invocations[0].idempotency_key == res.invocations[1].idempotency_key
    assert e.sleeps == [1.0]


def test_edge_8_already_running_service_is_skipped(env):
    e = env()
    e.adapters["winrm_jea"].set_service_status("PRN-SRV-01", "Spooler", "RUNNING")
    res = e.executor.execute_step(e.ctx(RESTART_PLAN))
    assert res.status == StepStatusEnum.SKIPPED_ALREADY_DONE
    assert res.attempts == 0 and _restart_calls(e) == []
    assert res.succeeded


# --- INC-2045 and edge cases 12, 13 ---


def test_inc_2045_one_attempt_plus_three_retries_then_failed(env):
    e = env()
    e.adapters["backup_api"].queue_fault("run_backup", MockFaultEnum.ERROR, times=4, error_code="BACKUP_JOB_FAILED")
    res = e.executor.execute_step(e.ctx(BACKUP_PLAN))
    assert res.status == StepStatusEnum.FAILED
    assert res.error_code == "RETRIES_EXHAUSTED"
    assert [i.attempt for i in res.invocations] == [1, 2, 3, 4]
    assert e.sleeps == [1.0, 2.0, 4.0]  # Backoff with jitter (rng fixed at the midpoint)
    assert e.adapters["backup_api"].jobs == {}


def test_edge_12_tool_fails_once_then_succeeds(env):
    e = env()
    e.adapters["winrm_jea"].queue_fault("get_service", MockFaultEnum.ERROR, error_code="HOST_UNREACHABLE")
    res = e.executor.execute_step(e.ctx(READ_PLAN))
    assert res.status == StepStatusEnum.SUCCEEDED and res.attempts == 2


def test_non_retryable_error_stops_after_one_attempt(env):
    e = env()
    plan = make_plan("INC-2041", ("winrm_jea", "get_service", {"name": "NoSuchSvc", "target_host": "PRN-SRV-01"}, L1))
    res = e.executor.execute_step(e.ctx(plan))
    assert (res.status, res.error_code, res.attempts) == (StepStatusEnum.FAILED, "SERVICE_NOT_FOUND", 1)


def test_tool_output_with_instructions_is_not_retried(env):
    e = env()
    e.adapters["winrm_jea"].queue_fault("get_service", MockFaultEnum.INJECTED_OUTPUT)
    res = e.executor.execute_step(e.ctx(READ_PLAN))
    assert (res.status, res.error_code, res.attempts) == (StepStatusEnum.FAILED, "OUTPUT_INVALID", 1)


def test_rejected_input_is_blocked_without_calling(env):
    e = env()
    plan = make_plan("INC-2041", ("winrm_jea", "get_service", {"name": "Spooler; Stop-Computer",
                                                                "target_host": "PRN-SRV-01"}, L1))
    res = e.executor.execute_step(e.ctx(plan))
    assert (res.status, res.error_code) == (StepStatusEnum.BLOCKED, "INPUT_INVALID")
    assert e.adapters["winrm_jea"].calls == []


# --- unknown outcomes ---


def test_timeout_on_unsafe_operation_without_state_check_goes_to_human(env):
    e = env()
    e.adapters["backup_api"].queue_fault("run_backup", MockFaultEnum.TIMEOUT_AFTER_APPLY)
    res = e.executor.execute_step(e.ctx(BACKUP_PLAN))
    assert (res.status, res.error_code, res.attempts) == (StepStatusEnum.OUTCOME_UNKNOWN, "OUTCOME_UNKNOWN", 1)
    assert len(e.adapters["backup_api"].jobs) == 1  # It did happen; a blind retry would have made two


def test_timeout_on_idempotent_operation_is_retried(env):
    e = env()
    e.adapters["winrm_jea"].queue_fault("flush_dns", MockFaultEnum.TIMEOUT_BEFORE_APPLY)
    res = e.executor.execute_step(e.ctx(FLUSH_PLAN))
    assert res.status == StepStatusEnum.SUCCEEDED and res.attempts == 2


def test_failed_state_check_after_timeout_goes_to_human(env):
    probe = StateProbe("winrm_jea", "get_service", lambda p: {"name": p["name"], "target_host": p["target_host"]},
                       lambda out: out.get("status") == "RUNNING", "service is running",
                       skip_if_already_desired=False)
    e = env(probes={("winrm_jea", "restart_service"): probe})
    e.adapters["winrm_jea"].queue_fault("restart_service", MockFaultEnum.TIMEOUT_BEFORE_APPLY)
    e.adapters["winrm_jea"].queue_fault("get_service", MockFaultEnum.ERROR, error_code="HOST_UNREACHABLE")
    res = e.executor.execute_step(e.ctx(RESTART_PLAN))
    assert (res.status, res.error_code) == (StepStatusEnum.OUTCOME_UNKNOWN, "OUTCOME_UNKNOWN")


# --- pre-checks: kill switch, discovery, freeze, locks ---


def test_kill_switch_before_step(env):
    e = env()
    e.kill_switch.engage_thread("INC-2041")
    res = e.executor.execute_step(e.ctx(RESTART_PLAN))
    assert (res.status, res.error_code) == (StepStatusEnum.STOPPED, "KILL_SWITCH")
    assert e.adapters["winrm_jea"].calls == []


def test_kill_switch_between_retries(env):
    e = env()
    e.adapters["backup_api"].queue_fault("run_backup", MockFaultEnum.ERROR, times=4, error_code="BACKUP_JOB_FAILED")
    e.executor._sleep = lambda seconds: e.kill_switch.engage_global()
    res = e.executor.execute_step(e.ctx(BACKUP_PLAN))
    assert (res.status, res.attempts) == (StepStatusEnum.STOPPED, 1)


def test_discovery_block_is_respected(env):
    e = env(exclude=("winrm_jea",))
    res = e.executor.execute_step(e.ctx(RESTART_PLAN))
    assert (res.status, res.error_code) == (StepStatusEnum.BLOCKED, "TOOL_MISSING")


def test_discovery_for_another_step_is_refused(env):
    e = env()
    good = e.ctx(SQL_PLAN, 1)
    wrong = StepContext(**{**good.__dict__, "step": SQL_PLAN.steps[1]})
    res = e.executor.execute_step(wrong)
    assert (res.status, res.error_code) == (StepStatusEnum.BLOCKED, "DISCOVERY_MISMATCH")


def test_change_freeze_blocks_prod_change_but_not_prod_read(env):
    now = datetime.utcnow()
    freeze = ChangeFreezeCalendar([FreezeWindow(name="Release freeze", start=now - timedelta(hours=1),
                                                end=now + timedelta(hours=1), environments=["PROD"],
                                                reason="Quarter-end release")])
    e = env(freeze=freeze)
    read = e.executor.execute_step(e.ctx(SQL_PLAN, 1))
    change = e.executor.execute_step(e.ctx(SQL_PLAN, 2))
    assert read.status == StepStatusEnum.SUCCEEDED
    assert (change.status, change.error_code) == (StepStatusEnum.BLOCKED, "CHANGE_FREEZE")
    assert _restart_calls(e) == []


def test_change_freeze_does_not_block_test_environment(env):
    now = datetime.utcnow()
    freeze = ChangeFreezeCalendar([FreezeWindow(name="Prod freeze", start=now - timedelta(hours=1),
                                                end=now + timedelta(hours=1), environments=["PROD"], reason="x" * 5)])
    e = env(freeze=freeze)
    assert e.executor.execute_step(e.ctx(RESTART_PLAN)).status == StepStatusEnum.SUCCEEDED


def test_change_without_lock_is_blocked(env):
    e = env()
    res = e.executor.execute_step(e.ctx(RESTART_PLAN, lock=False))
    assert (res.status, res.error_code) == (StepStatusEnum.BLOCKED, "LOCK_NOT_HELD")


def test_change_with_released_lock_is_blocked(env):
    e = env()
    ctx = e.ctx(RESTART_PLAN)
    e.locks.release(ctx.lease)
    res = e.executor.execute_step(ctx)
    assert (res.status, res.error_code) == (StepStatusEnum.BLOCKED, "STALE_LEASE")
    assert _restart_calls(e) == []


def test_lock_held_by_another_run_is_refused(env):
    e = env()
    ctx = e.ctx(RESTART_PLAN, run_id="run-A")
    stolen = StepContext(**{**ctx.__dict__, "run_id": "run-B"})
    res = e.executor.execute_step(stolen)
    assert res.error_code == "LOCK_NOT_HELD"


# --- audit (edge case 23) ---


def test_audit_down_means_no_action(env):
    e = env()
    e.audit.available = False
    res = e.executor.execute_step(e.ctx(RESTART_PLAN))
    assert (res.status, res.error_code) == (StepStatusEnum.BLOCKED, "AUDIT_UNAVAILABLE")
    assert e.adapters["winrm_jea"].calls == []


class _FailAfter(InMemoryAuditSink):
    def __init__(self, ok_events):
        super().__init__()
        self.ok_events = ok_events

    def record(self, *args, **kwargs):
        if len(self.events) >= self.ok_events:
            raise AuditUnavailableError("disk full")
        return super().record(*args, **kwargs)


def test_audit_lost_after_call_means_outcome_unknown(env):
    e = env()
    e.executor.audit = _FailAfter(ok_events=2)  # STEP_STARTED + intent succeed, result write fails
    res = e.executor.execute_step(e.ctx(READ_PLAN))
    assert (res.status, res.error_code) == (StepStatusEnum.OUTCOME_UNKNOWN, "AUDIT_UNAVAILABLE")


# --- credentials and redaction ---


def test_fresh_credential_per_attempt_and_always_revoked(env):
    source = InMemorySecretSource({"kv/winrm": {"username": "svc_jea", "password": "P@ss"}})
    broker = CredentialBroker(source, [CredentialBinding(tool_name="winrm_jea", path="kv/winrm", kind="PASSWORD")])
    e = env(broker=broker)
    e.adapters["winrm_jea"].queue_fault("get_service", MockFaultEnum.ERROR, error_code="HOST_UNREACHABLE")
    res = e.executor.execute_step(e.ctx(READ_PLAN))
    assert res.status == StepStatusEnum.SUCCEEDED
    assert source.read_count == 2
    assert broker.active_count == 0
    assert "P@ss" not in res.model_dump_json()


def test_vault_down_blocks_step(env):
    source = InMemorySecretSource({"kv/winrm": {"username": "u", "password": "p"}})
    source.available = False
    broker = CredentialBroker(source, [CredentialBinding(tool_name="winrm_jea", path="kv/winrm", kind="PASSWORD")])
    e = env(broker=broker)
    res = e.executor.execute_step(e.ctx(READ_PLAN))
    assert (res.status, res.error_code) == (StepStatusEnum.BLOCKED, "VAULT_UNAVAILABLE")


def test_secrets_in_tool_output_never_reach_evidence(env):
    e = env()
    e.adapters["winrm_jea"].queue_fault("get_service", MockFaultEnum.SECRET_IN_OUTPUT)
    res = e.executor.execute_step(e.ctx(READ_PLAN))
    raw = res.evidence[0].content["raw"]
    assert raw["api_key"] == REDACTED and "Hunter2!" not in raw["log"]


def test_default_kill_switch_is_the_orchestrators():
    from agents.a3_discovery import InMemoryLockManager
    from agents.a5_execution import StepExecutor
    from orchestrator.kill_switch import GLOBAL_KILL_SWITCH
    from tools.adapters.mock import build_mock_registry

    registry, _ = build_mock_registry()
    executor = StepExecutor(registry, InMemoryLockManager(), InMemoryAuditSink())
    assert executor.kill_switch is GLOBAL_KILL_SWITCH
