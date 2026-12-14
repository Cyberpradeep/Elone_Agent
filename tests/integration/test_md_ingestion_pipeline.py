"""End-to-end verification of Ingestion .md + YAML SOP loading, signing, and execution."""

from pathlib import Path
import pytest

from agents.a2_planning.bindings import BindingRegistry
from contracts.execution import InvocationOutcomeEnum, StepStatusEnum
from contracts.issue import IssuePriorityEnum, IssueSourceEnum
from contracts.state import EngineStateEnum
from contracts.verification import FinalStatusEnum
from hub_client.md_loader import MarkdownSOPCompileError, compile_markdown_sop
from hub_client.mock_hub import MockHubService
from orchestrator.runtime import EngineRuntime
from tools.adapters.mock import build_mock_registry

TENANT = "tenant-northwind"
# Markdown files cannot name their own approvers; the caller must (two distinct people).
DEV_APPROVERS = {
    "process_owner_approver": "owner.dev@example.test",
    "security_reviewer_approver": "reviewer.dev@example.test",
}
_REAL_KB_SOPS = Path(__file__).resolve().parents[2] / "knowledge_base" / "sops"
if not _REAL_KB_SOPS.exists():
    # Fallback when running inside git worktree where gitignored knowledge_base lives in parent repo root
    _candidate = Path(__file__).resolve().parents[4] / "knowledge_base" / "sops"
    if _candidate.exists():
        _REAL_KB_SOPS = _candidate


def _make_md_runtime(md_dir: Path, *, include_pilot_sops: bool = False):
    hub = MockHubService(include_pilot_sops=include_pilot_sops)
    bindings = BindingRegistry(register_defaults=include_pilot_sops)
    report = hub.load_markdown_directory(str(md_dir), tenant_id=TENANT, binding_registry=bindings, **DEV_APPROVERS)
    registry, adapters = build_mock_registry(hang_seconds=0.05)
    rt = EngineRuntime(
        hub_service=hub,
        registry=registry,
        binding_registry=bindings,
    )
    return rt, hub, adapters, report


def _approve_both(rt: EngineRuntime, issue_id: str) -> object:
    """Submit the second approval only when policy still requires one."""
    result = rt.approve_and_resume(
        issue_id,
        TENANT,
        approver_id="lead.1",
        approver_roles=["lead_operator"],
        approver_clearance="RESTRICTED",
    )
    if result.workflow_state == EngineStateEnum.AWAITING_APPROVAL:
        result = rt.approve_and_resume(
            issue_id,
            TENANT,
            approver_id="sec.1",
            approver_roles=["security_reviewer"],
            approver_clearance="RESTRICTED",
        )
    return result


def test_real_kb_sops_end_to_end_if_present():
    """Verify the 3 real ingestion .md playbooks compile, plan, approve, and succeed."""
    if not _REAL_KB_SOPS.exists():
        pytest.skip("Gitignored knowledge_base/sops directory not present in this checkout")

    rt, hub, adapters, report = _make_md_runtime(_REAL_KB_SOPS, include_pilot_sops=True)
    assert set(report["loaded"]) >= {
        "SOP-L1-APP-001",
        "SOP-SOP_SERVER_DOWN_MU",
        "SOP-SOP_HYBRID_LOCKED_",
    }
    assert report["rejected"] == []

    # 1. Command-based SOP: SOP-L1-APP-001
    res_app = rt.start_run(
        issue_id="INC-3101",
        tenant_id=TENANT,
        raw_text="SOP-L1-APP-001: Software Application Unblock Request for Code.exe on PRN-SRV-01",
        priority=IssuePriorityEnum.P3_MEDIUM,
        source=IssueSourceEnum.MANUAL,
    )
    assert res_app.workflow_state == EngineStateEnum.AWAITING_APPROVAL
    assert res_app.plan.sop.sop_id == "SOP-L1-APP-001"
    done_app = _approve_both(rt, "INC-3101")
    assert done_app.outcome.final_status == FinalStatusEnum.SUCCESS
    assert len(done_app.step_results) == 3

    # 2. Conditional command SOP: SOP-SOP_SERVER_DOWN_MU (Step 2 execute_if skips cleanly)
    res_srv = rt.start_run(
        issue_id="INC-3102",
        tenant_id=TENANT,
        raw_text=(
            "SOP-SOP_SERVER_DOWN_MU server down on PRN-SRV-01, "
            "service_name=Spooler, gateway_ip=10.0.0.1, port=8080"
        ),
        priority=IssuePriorityEnum.P2_HIGH,
    )
    assert res_srv.workflow_state == EngineStateEnum.AWAITING_APPROVAL
    assert res_srv.plan.sop.sop_id == "SOP-SOP_SERVER_DOWN_MU"
    done_srv = _approve_both(rt, "INC-3102")
    assert done_srv.outcome.final_status == FinalStatusEnum.SUCCESS
    statuses = [r.status for r in done_srv.step_results]
    assert statuses == [
        StepStatusEnum.SUCCEEDED,          # 1. Test-Connection
        StepStatusEnum.SKIPPED_CONDITION,  # 2. tracert skipped because host_reachable == true
        StepStatusEnum.SUCCEEDED,          # 3. Get-Service -> Stopped
        StepStatusEnum.SUCCEEDED,          # 4. Restart-Service
        StepStatusEnum.SUCCEEDED,          # 5. Get-EventLog
        StepStatusEnum.SUCCEEDED,          # 6. curl /health -> 200
    ]

    # 3. Hybrid tool_call + command SOP: SOP-SOP_HYBRID_LOCKED_
    res_hyb = rt.start_run(
        issue_id="INC-3103",
        tenant_id=TENANT,
        raw_text=(
            "SOP-SOP_HYBRID_LOCKED_ CoreID account locked for EL-001 "
            "manager_name=Alice Smith, department=Engineering, phone_last4=4321, "
            "ticket_id=INC-3103, email=user1@northwind.com"
        ),
        priority=IssuePriorityEnum.P2_HIGH,
    )
    assert res_hyb.workflow_state == EngineStateEnum.AWAITING_APPROVAL
    done_hyb = _approve_both(rt, "INC-3103")
    assert done_hyb.outcome.final_status == FinalStatusEnum.SUCCESS
    assert len(done_hyb.step_results) == 7
    assert adapters["solandra"].resolved_tickets["INC-3103"].startswith("Identity verified")
    assert len(adapters["email"].sent_emails) == 1
    assert adapters["email"].sent_emails[0]["to"] == "alex.rivera@northwind.internal"
    assert rt.audit_store.verify_chain("INC-3102", TENANT)
    assert rt.audit_store.verify_chain("INC-3103", TENANT)


def test_generic_unseen_md_sop_with_external_tool_and_branching(tmp_path):
    """Any newly authored .md SOP works with zero per-SOP Python code, including false/true branches."""
    md_file = tmp_path / "SOP-UNSEEN-901.md"
    md_file.write_text(
        """---
type: Playbook
sop_id: SOP-UNSEEN-901
title: Okta MFA Reset and Edge Cache Diagnostic
description: Checks Okta MFA enrollment, runs network ping, and invokes conditional reset.
category: identity
is_executable: true
required_entities:
  - hostname
  - account_id
trigger_words:
  - okta
  - mfa
  - enrollment
steps:
  - step_number: 1
    sop_step_description: Check Okta user MFA status
    step_type: tool_call
    platform: okta
    function_name: get_mfa_status
    comm_inputs:
      account_id: '{{entities.account_id}}'
    parse_instruction: "If response.status == 'OK', set variables.mfa_checked = true, else set variables.mfa_checked = false"
  - step_number: 2
    sop_step_description: Ping identity relay host
    step_type: command
    command: Test-Connection "{{entities.hostname}}" -Count 1
    shell: powershell
    execute_if: variables.mfa_checked == true
    parse_instruction: "If ping replies are received, set variables.relay_ok = true, else set variables.relay_ok = false"
  - step_number: 3
    sop_step_description: Trigger fallback diagnostic only if relay unreachable
    step_type: command
    command: nslookup "{{entities.hostname}}"
    shell: powershell
    execute_if: variables.relay_ok == false
  - step_number: 4
    sop_step_description: Unlock Okta MFA factor
    step_type: tool_call
    platform: okta
    function_name: reset_mfa_factor
    comm_inputs:
      account_id: '{{entities.account_id}}'
    execute_if: variables.relay_ok == true
---
# Unseen Okta MFA Playbook
""",
        encoding="utf-8",
    )

    rt, _, adapters, report = _make_md_runtime(tmp_path)
    assert report["loaded"] == ["SOP-UNSEEN-901"]

    res = rt.start_run(
        issue_id="INC-4101",
        tenant_id=TENANT,
        raw_text="SOP-UNSEEN-901: Okta MFA enrollment broken on PRN-SRV-01, account_id=ACC-42",
    )
    assert res.workflow_state == EngineStateEnum.AWAITING_APPROVAL
    done = _approve_both(rt, "INC-4101")
    assert done.outcome.final_status == FinalStatusEnum.SUCCESS
    assert [r.status for r in done.step_results] == [
        StepStatusEnum.SUCCEEDED,
        StepStatusEnum.SUCCEEDED,
        StepStatusEnum.SKIPPED_CONDITION,
        StepStatusEnum.SUCCEEDED,
    ]
    assert len(adapters["external_tool"].invocations) == 2
    assert adapters["external_tool"].invocations[0]["inputs"] == {"account_id": "ACC-42"}
    assert adapters["external_tool"].invocations[1]["function_name"] == "reset_mfa_factor"


def test_md_loader_rejects_unsafe_commands_and_single_approver(tmp_path):
    """AST-blocked commands and self-approved .md SOPs must fail closed at Hub compile time."""
    evil_md = tmp_path / "SOP-EVIL-001.md"
    evil_md.write_text(
        """---
sop_id: SOP-EVIL-001
title: Bad Script
steps:
  - step_number: 1
    sop_step_description: Download malware
    step_type: command
    command: powershell -EncodedCommand SGVsbG8gd29ybGQxMjM0NTY=
---
""",
        encoding="utf-8",
    )
    with pytest.raises(MarkdownSOPCompileError, match="AST violation|allowlist"):
        compile_markdown_sop(str(evil_md), **DEV_APPROVERS)

    self_approved = tmp_path / "SOP-SELF-001.md"
    self_approved.write_text(
        """---
sop_id: SOP-SELF-001
title: Self Approved Playbook
process_owner_approver: same@northwind.com
security_reviewer_approver: same@northwind.com
steps:
  - step_number: 1
    sop_step_description: Check hostname
    step_type: command
    command: hostname
---
""",
        encoding="utf-8",
    )
    # Approvers named inside the file are ignored: a file cannot approve itself.
    compiled = compile_markdown_sop(str(self_approved), **DEV_APPROVERS)
    assert {b.process_owner_approver for b in compiled.step_bindings} == {"owner.dev@example.test"}
    assert {b.security_reviewer_approver for b in compiled.step_bindings} == {"reviewer.dev@example.test"}
    # The caller cannot name the same person twice, and cannot leave approvers out.
    with pytest.raises(MarkdownSOPCompileError, match="(?i)two-person"):
        compile_markdown_sop(str(self_approved), process_owner_approver="same@example.test",
                             security_reviewer_approver="same@example.test")
    with pytest.raises(MarkdownSOPCompileError, match="required"):
        compile_markdown_sop(str(self_approved), process_owner_approver="", security_reviewer_approver="")


def test_shell_exec_blocks_command_injection_via_ticket_entity():
    """Shell metacharacters injected into ticket parameters must fail closed before execution."""
    registry, _ = build_mock_registry(hang_seconds=0.05)
    res = registry.invoke(
        "shell_exec",
        "run_readonly",
        {
            "target_host": "PRN-SRV-01",
            "command_template": 'tasklist /FI "IMAGENAME eq {{entities.executable}}"',
            "shell": "powershell",
            "resolved_params": {"executable": "Code.exe; Stop-Computer"},
        },
    )
    assert res.outcome == InvocationOutcomeEnum.FAILED
    assert res.error_code == "UNSAFE_COMMAND_PARAMETER"
