"""Tests for the five pilot mock adapters and the demo scenario behaviours."""

import pytest

from contracts.execution import InvocationOutcomeEnum
from tools.adapters.mock import MockFaultEnum, build_mock_registry, create_mock_adapters
from tools.registry.specs import ALL_TOOL_SPECS

# One valid call per registered operation
VALID_CALLS = {
    ("winrm_jea", "get_service"): {"name": "Spooler", "target_host": "PRN-SRV-01"},
    ("winrm_jea", "restart_service"): {"name": "Spooler", "target_host": "PRN-SRV-01"},
    ("winrm_jea", "nslookup"): {"target_host": "WKS-0142", "target": "gateway.local"},
    ("winrm_jea", "flush_dns"): {"target_host": "WKS-0142"},
    ("monitoring", "check_sql"): {"instance": "PROD-SQL-01"},
    ("backup_api", "agent_health"): {},
    ("backup_api", "run_backup"): {"policy": "FullDaily"},
    ("backup_api", "get_job_status"): {"job_id": "JOB-0001"},
    ("servicenow", "get_incident"): {"incident_number": "INC-2041"},
    ("servicenow", "add_work_note"): {"incident_number": "INC-2041", "note": "Engine restarted Spooler"},
    ("pagerduty", "trigger_page"): {
        "service_id": "PSQL001",
        "summary": "SQL server PROD-SQL-01 down, engine needs a human",
        "severity": "critical",
        "dedup_key": "INC-2043",
    },
    ("shell_exec", "run_readonly"): {
        "target_host": "PRN-SRV-01",
        "command_template": 'tasklist /FI "IMAGENAME eq {{entities.executable}}"',
        "shell": "powershell",
        "resolved_params": {"executable": "Code.exe"},
    },
    ("shell_exec", "run_mutating"): {
        "target_host": "PRN-SRV-01",
        # shell_exec runs only allowlisted read-only commands; state changes use typed adapters.
        "command_template": 'Get-Service -Name "{{entities.service_name}}"',
        "shell": "powershell",
        "resolved_params": {"service_name": "Spooler"},
    },
    ("solandra", "search_user"): {"employee_id": "EL-001"},
    ("solandra", "verify_caller_identity"): {
        "user_id": "USR-EL-001",
        "employee_id": "EL-001",
        "manager_name": "Alice Smith",
        "department": "Engineering",
        "phone_last4": "4321",
    },
    ("solandra", "generate_temporary_password"): {"user_id": "USR-EL-001"},
    ("solandra", "resolve_ticket"): {"ticket_id": "INC-2041", "resolution_note": "Unlocked"},
    ("email", "send_email"): {"to_email": "alice@northwind.com", "subject": "Unlocked", "body": "Ready"},
    ("external_tool", "invoke_readonly"): {"platform": "okta", "function_name": "get_user", "inputs": {"uid": "u1"}},
    ("external_tool", "invoke_mutating"): {"platform": "okta", "function_name": "unlock_user", "inputs": {"uid": "u1"}},
}


def test_there_is_a_mock_for_every_tool_and_handler_for_every_operation():
    adapters = create_mock_adapters()
    assert set(adapters) == {s.tool_name for s in ALL_TOOL_SPECS}
    for spec in ALL_TOOL_SPECS:
        for op in spec.operations:
            assert hasattr(adapters[spec.tool_name], f"_op_{op.name}"), f"{spec.tool_name}.{op.name}"


def test_every_operation_succeeds_with_valid_input():
    assert set(VALID_CALLS) == {(s.tool_name, op.name) for s in ALL_TOOL_SPECS for op in s.operations}
    registry, _ = build_mock_registry()
    # run_backup first so JOB-0001 exists for get_job_status
    order = sorted(VALID_CALLS, key=lambda k: k != ("backup_api", "run_backup"))
    for tool, op in order:
        res = registry.invoke(tool, op, VALID_CALLS[(tool, op)])
        assert res.outcome == InvocationOutcomeEnum.SUCCESS, f"{tool}.{op}: {res.error_code} {res.error_message}"


def test_mocks_are_independent_instances():
    a, b = create_mock_adapters(), create_mock_adapters()
    a["winrm_jea"].set_service_status("PRN-SRV-01", "Spooler", "RUNNING")
    assert b["winrm_jea"].hosts["prn-srv-01"]["services"]["spooler"]["status"] == "STOPPED"


# --- Demo scenarios ---


def test_inc_2041_print_spooler_timeout_then_state_check():
    registry, adapters = build_mock_registry(hang_seconds=0.3)
    params = {"name": "Spooler", "target_host": "PRN-SRV-01"}
    assert registry.invoke("winrm_jea", "get_service", params).output["status"] == "STOPPED"

    adapters["winrm_jea"].queue_fault("restart_service", MockFaultEnum.TIMEOUT_AFTER_APPLY)
    first = registry.invoke("winrm_jea", "restart_service", params, timeout_seconds=0.05)
    assert first.outcome == InvocationOutcomeEnum.TIMEOUT_UNKNOWN

    # Re-reading state shows the restart applied, so a safe executor would not restart again
    assert registry.invoke("winrm_jea", "get_service", params).output["status"] == "RUNNING"


def test_inc_2042_dns_cache_already_clean_and_name_resolves():
    registry, adapters = build_mock_registry()
    assert adapters["winrm_jea"].hosts["wks-0142"]["dns_cache_entries"] == 0
    res = registry.invoke("winrm_jea", "nslookup", {"target_host": "WKS-0142", "target": "gateway.local"})
    assert res.output["resolved"] is True
    assert res.output["addresses"] == ["10.20.0.1"]


def test_inc_2043_missing_tool_blocks_restart_but_diagnostics_and_paging_work():
    registry, _ = build_mock_registry(exclude=("winrm_jea",))
    diag = registry.invoke("monitoring", "check_sql", {"instance": "PROD-SQL-01"})
    assert diag.outcome == InvocationOutcomeEnum.SUCCESS
    assert diag.output["reachable"] is False

    restart = registry.invoke("winrm_jea", "restart_service", {"name": "MSSQLSERVER", "target_host": "PROD-SQL-01"})
    assert restart.outcome == InvocationOutcomeEnum.REJECTED
    assert restart.error_code == "TOOL_MISSING"

    page = registry.invoke("pagerduty", "trigger_page", VALID_CALLS[("pagerduty", "trigger_page")])
    assert page.outcome == InvocationOutcomeEnum.SUCCESS


def test_inc_2045_backup_fails_on_attempt_and_all_three_retries():
    registry, adapters = build_mock_registry()
    adapters["backup_api"].queue_fault(
        "run_backup", MockFaultEnum.ERROR, times=4, error_code="BACKUP_JOB_FAILED", message="Target volume offline"
    )
    outcomes = [registry.invoke("backup_api", "run_backup", {"policy": "FullDaily"}) for _ in range(4)]
    assert all(r.outcome == InvocationOutcomeEnum.FAILED for r in outcomes)
    assert {r.error_code for r in outcomes} == {"BACKUP_JOB_FAILED"}
    assert adapters["backup_api"].jobs == {}  # Side-effect check: no job was created
    assert adapters["backup_api"].pending_faults("run_backup") == 0


# --- Tool-specific behaviour ---


def test_restart_reports_previous_status():
    registry, _ = build_mock_registry()
    res = registry.invoke("winrm_jea", "restart_service", {"name": "Spooler", "target_host": "PRN-SRV-01"})
    assert res.output == {"name": "Spooler", "previous_status": "STOPPED", "status": "RUNNING"}


def test_unknown_service_policy_incident_and_job_fail_cleanly():
    registry, _ = build_mock_registry()
    cases = [
        ("winrm_jea", "get_service", {"name": "NoSuchSvc", "target_host": "PRN-SRV-01"}, "SERVICE_NOT_FOUND"),
        ("monitoring", "check_sql", {"instance": "OTHER-SQL"}, "INSTANCE_NOT_MONITORED"),
        ("backup_api", "run_backup", {"policy": "Weekly"}, "POLICY_NOT_FOUND"),
        ("backup_api", "get_job_status", {"job_id": "JOB-9999"}, "JOB_NOT_FOUND"),
        ("servicenow", "get_incident", {"incident_number": "INC-9999"}, "INCIDENT_NOT_FOUND"),
    ]
    for tool, op, params, code in cases:
        res = registry.invoke(tool, op, params)
        assert (res.outcome, res.error_code) == (InvocationOutcomeEnum.FAILED, code), f"{tool}.{op}"


def test_backup_job_status_follows_configured_outcome():
    registry, adapters = build_mock_registry()
    adapters["backup_api"].job_outcome = "FAILED"
    job_id = registry.invoke("backup_api", "run_backup", {"policy": "FullDaily"}).output["job_id"]
    assert registry.invoke("backup_api", "get_job_status", {"job_id": job_id}).output["status"] == "FAILED"


def test_servicenow_work_notes_are_appended():
    registry, adapters = build_mock_registry()
    params = VALID_CALLS[("servicenow", "add_work_note")]
    first = registry.invoke("servicenow", "add_work_note", params).output["note_id"]
    second = registry.invoke("servicenow", "add_work_note", params).output["note_id"]
    assert first != second
    assert len(adapters["servicenow"].work_notes["INC-2041"]) == 2


def test_pagerduty_is_deduplicated_by_dedup_key():
    registry, adapters = build_mock_registry()
    params = VALID_CALLS[("pagerduty", "trigger_page")]
    a = registry.invoke("pagerduty", "trigger_page", params)
    b = registry.invoke("pagerduty", "trigger_page", params)
    assert a.output["accepted"] and b.output["accepted"]
    assert b.raw["deduplicated"] is True
    assert len(adapters["pagerduty"].pages) == 1


def test_queue_fault_rejects_unknown_operation():
    adapters = create_mock_adapters()
    with pytest.raises(ValueError):
        adapters["winrm_jea"].queue_fault("format_disk", MockFaultEnum.ERROR)


def test_calls_are_recorded_for_assertions():
    registry, adapters = build_mock_registry()
    registry.invoke("monitoring", "check_sql", {"instance": "PROD-SQL-01"})
    assert adapters["monitoring"].calls == [{"operation": "check_sql", "request": {"instance": "PROD-SQL-01"}}]
