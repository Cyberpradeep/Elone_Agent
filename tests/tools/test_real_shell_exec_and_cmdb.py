"""Tests for real Asset CSV CMDB loading, employee name lookup, and RealShellExec.

RealShellExec is exercised through fake transports only: no test starts PowerShell,
cmd, SSH or WinRM (tests/conftest.py enforces this for the whole suite).
"""

from pathlib import Path

import pytest

from agents.a1_understanding.intake import intake_ticket
from agents.a2_planning.bindings import BindingRegistry
from agents.a3_discovery.cmdb import pilot_and_asset_cmdb
from contracts.execution import InvocationOutcomeEnum
from contracts.state import EngineStateEnum
from contracts.verification import FinalStatusEnum
from hub_client.mock_hub import MockHubService
from orchestrator.runtime import EngineRuntime
from shared.asset_lookup import extract_and_lookup_asset, lookup_asset_by_identifier
from tools.adapters.mock import build_mock_registry
from tools.adapters.real.shell_exec import RealShellExec
from tools.adapters.shell_common import extract_shell_parsed_fields

TENANT = "tenant-northwind"


def test_asset_lookup_supports_employee_name_and_hostname():
    by_name = lookup_asset_by_identifier("Priya Nair")
    assert by_name is not None
    assert by_name["emp_id"] == "EL-002"
    assert by_name["hostname"] == "WKS-102"

    by_host = lookup_asset_by_identifier("WKS-102")
    assert by_host is not None
    assert by_host["employee_name"] == "Priya Nair"

    extracted = extract_and_lookup_asset("Please unblock Code.exe for Priya")
    assert extracted["emp_id"] == "EL-002"
    assert extracted["hostname"] == "WKS-102"


def test_pilot_and_asset_cmdb_loads_valid_csv_devices_and_skips_invalid():
    cmdb = pilot_and_asset_cmdb(TENANT)
    assert cmdb.lookup("PRN-SRV-01", TENANT) is not None
    assert cmdb.lookup("WKS-102", TENANT) is not None
    assert cmdb.lookup("WKS-101", TENANT) is not None
    assert cmdb.lookup("WKS-103", TENANT) is not None
    assert cmdb.lookup("target machine", TENANT) is None


def test_intake_scrubs_password_when_employee_matched_by_name():
    hub = MockHubService(include_pilot_sops=True)
    res = intake_ticket(
        raw_text="Print spooler stuck for Priya on PRN-SRV-01",
        tenant_id=TENANT,
        issue_id="INC-5001",
        hub_client=hub,
    )
    assert "password" not in res.issue.entities
    assert res.issue.entities["employee_name"] == "Priya Nair"
    assert res.issue.entities["emp_id"] == "EL-002"


def _fake_runner(calls, *, exit_code=0, stdout="ok", stderr=""):
    def run(**kwargs):
        calls.append(kwargs)
        return {"exit_code": exit_code, "stdout": stdout, "stderr": stderr}
    return run


def test_real_shell_exec_runs_allowlisted_command_via_transport_and_blocks_injections():
    calls = []
    registry, _ = build_mock_registry(hang_seconds=0.1)
    registry.register_adapter(RealShellExec(winrm_runner=_fake_runner(calls, stdout="WKS-101")),
                              granted_scopes={"shell.read", "shell.execute"})

    ok = registry.invoke(
        "shell_exec",
        "run_readonly",
        {"target_host": "localhost", "command_template": "hostname", "shell": "powershell", "resolved_params": {}},
        timeout_seconds=15.0,
    )
    assert ok.outcome == InvocationOutcomeEnum.SUCCESS
    assert ok.output["mode"] == "real"
    assert ok.output["exit_code"] == 0
    assert "WKS-101" in ok.output["stdout"]
    assert calls[0]["command"] == "hostname"

    blocked = registry.invoke(
        "shell_exec",
        "run_readonly",
        {
            "target_host": "localhost",
            "command_template": 'tasklist /FI "IMAGENAME eq {{entities.executable}}"',
            "shell": "powershell",
            "resolved_params": {"executable": "Code.exe; calc.exe"},
        },
        timeout_seconds=15.0,
    )
    assert blocked.outcome == InvocationOutcomeEnum.FAILED
    assert blocked.error_code == "UNSAFE_COMMAND_PARAMETER"
    assert len(calls) == 1  # The blocked command never reached the transport


def test_real_shell_exec_mutating_failure_and_transport_error():
    fail_shell = RealShellExec(
        winrm_runner=lambda **kw: {"exit_code": 5, "stdout": "", "stderr": "Access is denied"}
    )
    registry, _ = build_mock_registry(hang_seconds=0.1)
    registry.register_adapter(fail_shell, granted_scopes={"shell.read", "shell.execute"})

    res = registry.invoke(
        "shell_exec",
        "run_mutating",
        {
            "target_host": "localhost",
            "command_template": "Get-Service -Name Spooler",
            "shell": "powershell",
            "resolved_params": {},
        },
    )
    assert res.outcome == InvocationOutcomeEnum.FAILED
    assert res.error_code == "COMMAND_EXECUTION_FAILED"

    err_shell = RealShellExec(
        winrm_runner=lambda **kw: {"exit_code": -1, "stdout": "", "stderr": "WinRM error", "error": "timeout"}
    )
    registry.register_adapter(err_shell, granted_scopes={"shell.read", "shell.execute"})
    res2 = registry.invoke(
        "shell_exec",
        "run_readonly",
        {
            "target_host": "localhost",
            "command_template": "hostname",
            "shell": "powershell",
            "resolved_params": {},
        },
    )
    assert res2.outcome == InvocationOutcomeEnum.FAILED
    assert res2.error_code == "SHELL_TRANSPORT_ERROR"


def test_shell_parsed_fields_and_ssh_dispatch():
    assert extract_shell_parsed_fields("ping -n 1 host", "Reply from 10.0.0.1", 0)["host_reachable"] is True
    assert extract_shell_parsed_fields("Get-Service Spooler", "Running Spooler", 0)["status"] == "Running"
    assert extract_shell_parsed_fields("Get-Service Spooler", "Stopped Spooler", 0)["status"] == "Stopped"
    assert extract_shell_parsed_fields("Restart-Service Spooler", "", 0)["service_restarted"] is True
    assert extract_shell_parsed_fields("curl -s http://localhost", "200", 0)["http_code"] == 200

    ssh_calls = []
    sh_exec = RealShellExec(ssh_runner=lambda **kw: (ssh_calls.append(kw), {"exit_code": 0, "stdout": "ok", "stderr": ""})[1])
    reg, _ = build_mock_registry(hang_seconds=0.1)
    reg.register_adapter(sh_exec, granted_scopes={"shell.read", "shell.execute"})
    res = reg.invoke("shell_exec", "run_readonly", {"target_host": "linux-1", "command_template": "uptime", "shell": "bash", "resolved_params": {}})
    assert res.outcome == InvocationOutcomeEnum.SUCCESS and ssh_calls[0]["shell"] == "bash"


def test_real_kb_app_unblock_for_employee_name_runs_readonly_commands_via_fake_transport(tmp_path, monkeypatch):
    kb_sops = Path(__file__).resolve().parents[2] / "knowledge_base" / "sops"
    if not kb_sops.exists() or not any(kb_sops.rglob("*.md")):
        pytest.skip("Gitignored knowledge_base/sops playbooks are not present in this checkout")

    tmp_csv = tmp_path / "assets.csv"
    tmp_csv.write_text(
        "EMP_ID,EMP_NAME,EMP_MAIL,DV_ID,DV_OS,DV_IP,DV_USER\n"
        "EL-099,Jordan Local,jordan.local@northwind.internal,DV_EL_099,Windows 11,localhost,svc_local\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ELONE_ASSET_CSV", str(tmp_csv))

    hub = MockHubService(include_pilot_sops=False)
    reg = BindingRegistry(register_defaults=False)
    hub.load_markdown_directory(str(kb_sops), tenant_id=TENANT, binding_registry=reg,
                                process_owner_approver="owner.dev@example.test",
                                security_reviewer_approver="reviewer.dev@example.test")
    calls = []

    def fake_transport(**kwargs):
        calls.append(kwargs["command"])
        if "tasklist" in kwargs["command"].lower():
            return {"exit_code": 0, "stdout": "INFO: No tasks are running which match the specified criteria.", "stderr": ""}
        return {"exit_code": 1, "stdout": "", "stderr": "ERROR: The system was unable to find the specified registry key or value."}

    registry, _ = build_mock_registry(hang_seconds=0.1)
    registry.register_adapter(RealShellExec(winrm_runner=fake_transport), granted_scopes={"shell.read", "shell.execute"})

    rt = EngineRuntime(
        hub_service=hub,
        registry=registry,
        cmdb=pilot_and_asset_cmdb(TENANT),
        binding_registry=reg,
        call_timeout_seconds=None,
    )
    started = rt.start_run(
        issue_id="INC-5100",
        tenant_id=TENANT,
        raw_text="SOP-L1-APP-001: Please check notepad.exe for Jordan Local",
    )
    assert started.workflow_state == EngineStateEnum.AWAITING_APPROVAL
    done = rt.approve_and_resume(
        "INC-5100", TENANT, approver_id="lead.1", approver_roles=["lead_operator"], approver_clearance="RESTRICTED"
    )
    if done.workflow_state == EngineStateEnum.AWAITING_APPROVAL:
        done = rt.approve_and_resume(
            "INC-5100", TENANT, approver_id="sec.1", approver_roles=["security_reviewer"], approver_clearance="RESTRICTED"
        )
    assert done.outcome.final_status == FinalStatusEnum.SUCCESS
    assert done.step_results[0].output["mode"] == "real"
    assert done.step_results[1].output["mode"] == "real"
    assert calls and all("reg delete" not in c.lower() for c in calls)
