"""Tests for the A3 tool discovery agent."""

import pytest

from agents.a3_discovery import (
    InMemoryCmdb,
    InMemoryLockManager,
    LockConflictError,
    ToolDiscovery,
    synthetic_pilot_cmdb,
)
from agents.a3_discovery.cmdb import CmdbRecord
from contracts.discovery import DiscoveryReport, TargetStatusEnum
from contracts.plan import ExecutionPlan, ExecutionStep
from contracts.policy import EnvironmentEnum, RiskLevelEnum
from contracts.sop import SOPReference
from tools.adapters.mock import build_mock_registry

TENANT = "tenant-northwind"
L1, L2, L3 = RiskLevelEnum.LEVEL_1_READONLY, RiskLevelEnum.LEVEL_2_LOW_MUTATION, RiskLevelEnum.LEVEL_3_HIGH_MUTATION


def _plan(issue_id, sop_id, *steps):
    sop = SOPReference(sop_id=sop_id, version="1.0.0", canonical_hash="a" * 64, title="Synthetic SOP",
                       tenant_id=TENANT)
    built = [
        ExecutionStep(step_number=i, title=f"Step {i}", tool_name=t, operation=o, parameters=p, risk_level=r)
        for i, (t, o, p, r) in enumerate(steps, start=1)
    ]
    return ExecutionPlan.create(issue_id=issue_id, sop=sop, steps=built)


SPOOLER_PLAN = _plan(
    "INC-2041", "SOP-WIN-014",
    ("winrm_jea", "get_service", {"name": "Spooler", "target_host": "PRN-SRV-01"}, L1),
    ("winrm_jea", "restart_service", {"name": "Spooler", "target_host": "PRN-SRV-01"}, L3),
    ("servicenow", "add_work_note", {"incident_number": "INC-2041", "note": "Restarted"}, L2),
)

SQL_PLAN = _plan(
    "INC-2043", "SOP-DB-021",
    ("monitoring", "check_sql", {"instance": "PROD-SQL-01"}, L1),
    ("winrm_jea", "restart_service", {"name": "MSSQLSERVER", "target_host": "PROD-SQL-01"}, L3),
    ("pagerduty", "trigger_page", {"service_id": "PSQL001", "summary": "SQL down", "severity": "critical",
                                   "dedup_key": "INC-2043"}, L2),
)

BACKUP_PLAN = _plan(
    "INC-2045", "SOP-BKP-003",
    ("backup_api", "agent_health", {}, L1),
    ("backup_api", "run_backup", {"policy": "FullDaily"}, L3),
)


def _discovery(exclude=(), cmdb=None):
    registry, adapters = build_mock_registry(exclude=exclude)
    return ToolDiscovery(registry, cmdb or synthetic_pilot_cmdb(TENANT), InMemoryLockManager()), registry, adapters


# --- happy paths ---


def test_inc_2041_all_steps_ready_with_one_lock():
    discovery, _, _ = _discovery()
    report = discovery.discover(SPOOLER_PLAN, TENANT)
    assert report.ready_to_execute
    assert report.plan_hash == SPOOLER_PLAN.plan_hash
    read, restart, note = report.steps
    assert read.read_only and read.resource_key is None
    assert read.target_status == TargetStatusEnum.RESOLVED and read.target == "prn-srv-01"
    assert restart.resource_key == f"{TENANT}/host/prn-srv-01/service/spooler"
    assert note.target_status == TargetStatusEnum.NOT_APPLICABLE and note.resource_key is None
    assert report.lock_keys == [f"{TENANT}/host/prn-srv-01/service/spooler"]
    assert report.target_environment == EnvironmentEnum.TEST


def test_inc_2045_backup_locks_policy_not_host():
    discovery, _, _ = _discovery()
    report = discovery.discover(BACKUP_PLAN, TENANT)
    assert report.ready_to_execute
    assert report.lock_keys == [f"{TENANT}/backup-policy/fulldaily"]
    assert report.steps[0].target_status == TargetStatusEnum.NOT_APPLICABLE


# --- INC-2043: production, missing tool, diagnostics still run ---


def test_inc_2043_missing_tool_blocks_restart_but_diagnostics_and_page_stay_runnable():
    discovery, _, _ = _discovery(exclude=("winrm_jea",))
    report = discovery.discover(SQL_PLAN, TENANT)
    assert not report.ready_to_execute
    check, restart, page = report.steps
    assert restart.blocked_reasons == ["TOOL_MISSING"]
    assert check.ready and check.read_only
    assert page.ready
    assert [s.step_number for s in report.runnable_diagnostics] == [1]
    assert report.target_environment == EnvironmentEnum.PROD  # Policy applies production +1


# --- edge cases 5, 6, 7: tool checks ---


@pytest.mark.parametrize(
    "setup,reason",
    [
        (lambda r, a: r.unregister_adapter("winrm_jea"), "TOOL_MISSING"),
        (lambda r, a: setattr(a["winrm_jea"], "connected", False), "TOOL_DISCONNECTED"),
        (lambda r, a: r.revoke_scopes("winrm_jea", ["service.restart"]), "TOOL_NOT_AUTHORISED"),
    ],
)
def test_tool_problems_block_the_step(setup, reason):
    discovery, registry, adapters = _discovery()
    setup(registry, adapters)
    restart = discovery.discover(SPOOLER_PLAN, TENANT).steps[1]
    assert reason in restart.blocked_reasons
    if reason == "TOOL_NOT_AUTHORISED":
        assert restart.missing_scopes == ["service.restart"]


def test_unregistered_tool_is_blocked_and_treated_as_state_changing():
    discovery, _, _ = _discovery()
    plan = _plan("INC-2050", "SOP-WIN-099", ("powershell_raw", "run_script", {"target_host": "PRN-SRV-01"}, L3))
    step = discovery.discover(plan, TENANT).steps[0]
    assert "UNREGISTERED_TOOL" in step.blocked_reasons
    assert step.read_only is False


# --- edge case 38: target checks ---


@pytest.mark.parametrize(
    "host,status",
    [
        ("UNKNOWN-01", TargetStatusEnum.NOT_IN_INVENTORY),
        ("DC-01", TargetStatusEnum.OUT_OF_SCOPE),
    ],
)
def test_target_not_in_inventory_or_out_of_scope_blocks(host, status):
    discovery, _, _ = _discovery()
    plan = _plan("INC-2050", "SOP-WIN-014", ("winrm_jea", "restart_service", {"name": "Spooler", "target_host": host}, L3))
    step = discovery.discover(plan, TENANT).steps[0]
    assert step.target_status == status
    assert step.blocked_reasons == [f"TARGET_{status.value}"]
    assert step.resource_key == f"{TENANT}/tool/winrm_jea"  # No resolved host: lock falls back to the whole tool


def test_other_tenants_host_is_not_in_inventory():
    discovery, _, _ = _discovery()
    step = discovery.discover(SPOOLER_PLAN, "tenant-other").steps[0]
    assert step.target_status == TargetStatusEnum.NOT_IN_INVENTORY


def test_linux_host_is_os_mismatch_for_winrm():
    cmdb = InMemoryCmdb([CmdbRecord(hostname="PRN-SRV-01", tenant_id=TENANT, environment="TEST", os="linux",
                                    ci_class="server", managed_by_engine=True)])
    discovery, _, _ = _discovery(cmdb=cmdb)
    assert discovery.discover(SPOOLER_PLAN, TENANT).steps[0].target_status == TargetStatusEnum.OS_MISMATCH


def test_placeholder_target_is_unresolved_and_blocked():
    discovery, _, _ = _discovery()
    plan = _plan("INC-2050", "SOP-WIN-014",
                 ("winrm_jea", "get_service", {"name": "Spooler", "target_host": "${steps.host}"}, L1))
    step = discovery.discover(plan, TENANT).steps[0]
    assert step.target_status == TargetStatusEnum.UNRESOLVED and not step.ready


def test_sql_instance_name_resolves_by_host_part():
    discovery, _, _ = _discovery()
    plan = _plan("INC-2050", "SOP-DB-021", ("monitoring", "check_sql", {"instance": "PROD-SQL-01\\SQLEXPRESS"}, L1))
    step = discovery.discover(plan, TENANT).steps[0]
    assert step.target == "prod-sql-01"
    assert step.target_status == TargetStatusEnum.RESOLVED


# --- locks (edge case 20) ---


def test_two_runs_on_same_resource_conflict_until_released():
    discovery, _, _ = _discovery()
    report = discovery.discover(SPOOLER_PLAN, TENANT)
    leases = discovery.acquire_locks(report, "run-INC-2041-a")
    assert len(leases) == 1 and leases[0].fencing_token == 1
    with pytest.raises(LockConflictError):
        discovery.acquire_locks(report, "run-INC-2041-b")
    discovery.locks.release_all("run-INC-2041-a")
    assert discovery.acquire_locks(report, "run-INC-2041-b")[0].fencing_token == 2


def test_blocked_steps_take_no_locks():
    discovery, _, _ = _discovery(exclude=("winrm_jea",))
    report = discovery.discover(SQL_PLAN, TENANT)
    assert discovery.acquire_locks(report, "run-INC-2043") == []


def test_different_services_on_same_host_do_not_conflict():
    discovery, _, _ = _discovery()
    other = _plan("INC-2050", "SOP-WIN-014",
                  ("winrm_jea", "flush_dns", {"target_host": "PRN-SRV-01"}, L2))
    discovery.acquire_locks(discovery.discover(SPOOLER_PLAN, TENANT), "run-a")
    assert discovery.acquire_locks(discovery.discover(other, TENANT), "run-b")


# --- contract ---


def test_report_round_trips_through_json():
    discovery, _, _ = _discovery(exclude=("winrm_jea",))
    report = discovery.discover(SQL_PLAN, TENANT)
    restored = DiscoveryReport.model_validate_json(report.model_dump_json())
    assert restored == report
    assert [s.step_number for s in restored.blocked_steps] == [2]
