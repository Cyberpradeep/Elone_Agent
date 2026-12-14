"""Step 4b: approved binding files, rules a)-e), the Hub-to-planner adapter and manual hand-over.

All Hub data comes from tests/fixtures/hub_api_v1_examples.json through a fake transport.
"""

import copy
import json
import os
from typing import Any, Dict, List, Optional

import pytest
import yaml
from pydantic import SecretStr

from agents.a2_planning.binding_files import (
    ApprovedBindingSet,
    BindingFileError,
    BindingRefusedError,
    load_approvers_file,
    load_binding_file,
)
from agents.a2_planning.bindings import BindingRegistry, compute_binding_hash
from agents.a2_planning.planner import DeterministicPlanner
from agents.a6_verification.final_status import decide_final_status
from contracts.canonical import compute_canonical_hash
from contracts.execution import StepStatusEnum
from contracts.issue import Issue
from contracts.plan import HUMAN_HANDOVER_TOOL, MANUAL_STEP_TYPE
from contracts.policy import RiskLevelEnum
from contracts.sop import SignedSOPPayload
from contracts.verification import FinalStatusEnum
from hub_client.client import HubClient
from hub_client.factory import BoundHubClient, StaticHubTokenManager
from hub_client.hub_plan_adapter import build_planner_steps, to_plannable_sop
from tools.adapters.mock import build_mock_registry

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
FIXTURE_PATH = os.path.join(REPO_ROOT, "tests", "fixtures", "hub_api_v1_examples.json")
TENANT = "tn_northwind"
OWNER, REVIEWER = "example.process.owner", "example.security.reviewer"


@pytest.fixture(autouse=True)
def _dev_env(monkeypatch):
    monkeypatch.setenv("ELONE_ENV", "dev")


def _fixture() -> Dict[str, Any]:
    with open(FIXTURE_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def _hub_sop(steps: Optional[List[Dict[str, Any]]] = None) -> SignedSOPPayload:
    """The fixture SOP, optionally with other plain-language steps (hash recomputed)."""
    body = copy.deepcopy(_fixture()["GET /api/v1/sops/{sop_id}"]["body"])
    if steps is not None:
        body["body_json"]["steps"] = steps
        body["canonical_sha256"] = compute_canonical_hash(body["body_json"])
        body["sop"]["canonical_hash"] = body["canonical_sha256"]
    return SignedSOPPayload.model_validate({k: body[k] for k in (
        "sop", "body_json", "canonical_sha256", "ed25519_signature", "key_id", "status", "signed_at")})


def _hub_step(n: int, action: str = "Check the service") -> Dict[str, Any]:
    return {"n": n, "action": action, "input": "", "expected_outcome": None, "warning": None,
            "requires_approval": False, "step_type": "command"}


def _binding_doc(sop: SignedSOPPayload, steps: List[Dict[str, Any]], **over) -> Dict[str, Any]:
    doc = {
        "sop_id": sop.sop.sop_id, "sop_version": sop.sop.version, "canonical_sha256": sop.canonical_sha256,
        "process_owner_approver": OWNER, "security_reviewer_approver": REVIEWER,
        "approved_at": "2026-12-14T00:00:00Z", "steps": steps,
    }
    doc.update(over)
    return doc


def _approvers_doc(examples_only: bool = True, tenant: str = TENANT) -> Dict[str, Any]:
    return {"examples_only": examples_only,
            "tenants": {tenant: {"process_owners": [OWNER], "security_reviewers": [REVIEWER]}}}


def _write_dir(tmp_path, binding: Optional[Dict[str, Any]], approvers: Optional[Dict[str, Any]] = None,
               sop_dir: Optional[str] = None, version: Optional[str] = None):
    root = tmp_path / "bindings"
    root.mkdir(exist_ok=True)
    if approvers is not None:
        (root / "APPROVERS.yaml").write_text(yaml.safe_dump(approvers), encoding="utf-8")
    if binding is not None:
        d = root / (sop_dir or binding["sop_id"])
        d.mkdir(exist_ok=True)
        (d / f"{version or binding['sop_version']}.yaml").write_text(yaml.safe_dump(binding), encoding="utf-8")
    return str(root)


def _service_step(n: int) -> Dict[str, Any]:
    return {"step": n, "tool": "winrm_jea", "op": "get_service", "params": [
        {"param_name": "name", "source": "SOP_CONSTANT", "source_key": "name", "static_value": "Spooler"},
        {"param_name": "target_host", "source": "TICKET_ENTITY", "source_key": "hostname"},
    ]}


def _approve(tmp_path, sop, binding_steps, approvers=None, tool_registry=None, **over):
    root = _write_dir(tmp_path, _binding_doc(sop, binding_steps, **over),
                      _approvers_doc() if approvers is None else approvers)
    registry = BindingRegistry(register_defaults=False)
    bset = ApprovedBindingSet.load_directory(root)
    bf = bset.approve_plan_bindings(sop, registry, tool_registry or build_mock_registry(hang_seconds=0.01)[0])
    return bf, registry


# --- the shipped example files --------------------------------------------------------


def test_shipped_example_binding_matches_the_hub_fixture_sop():
    bset = ApprovedBindingSet.load_directory(os.path.join(REPO_ROOT, "bindings"))
    registry = BindingRegistry(register_defaults=False)
    bf = bset.approve_plan_bindings(_hub_sop(), registry, build_mock_registry(hang_seconds=0.01)[0])
    assert bf.sop_id == "SOP-V1-ALPHA"
    binding = registry.get("SOP-V1-ALPHA", "1.0.0", 1)
    assert binding is not None and binding.tool_name == HUMAN_HANDOVER_TOOL


def test_shipped_approvers_file_is_marked_as_examples_and_refused_in_prod(monkeypatch):
    approvers = load_approvers_file(os.path.join(REPO_ROOT, "bindings", "APPROVERS.yaml"))
    assert approvers.examples_only is True
    monkeypatch.setenv("ELONE_ENV", "prod")
    bset = ApprovedBindingSet.load_directory(os.path.join(REPO_ROOT, "bindings"))
    with pytest.raises(BindingRefusedError, match="example approvers only"):
        bset.approve_plan_bindings(_hub_sop(), BindingRegistry(register_defaults=False),
                                   build_mock_registry(hang_seconds=0.01)[0])


def test_codeowners_covers_bindings():
    with open(os.path.join(REPO_ROOT, ".github", "CODEOWNERS"), encoding="utf-8") as fh:
        rules = [line.split()[0] for line in fh if line.strip() and not line.startswith("#")]
    assert "/bindings/" in rules


# --- loading and the binding hash -----------------------------------------------------


def test_bound_and_manual_steps_register_with_computed_hash_not_dev_only(tmp_path, monkeypatch):
    sop = _hub_sop([_hub_step(1), _hub_step(2, "Call the user")])
    bf, registry = _approve(tmp_path, sop, [_service_step(1), {"step": 2, "manual": True, "reason": "Talk to user"}],
                            approvers=_approvers_doc(examples_only=False))
    b1 = registry.get(sop.sop.sop_id, sop.sop.version, 1)
    assert b1.tool_name == "winrm_jea" and b1.operation == "get_service"
    assert b1.binding_hash == compute_binding_hash(
        sop.sop.sop_id, sop.sop.version, 1, "winrm_jea", "get_service", list(b1.parameter_bindings), OWNER, REVIEWER)
    assert registry.get(sop.sop.sop_id, sop.sop.version, 2).tool_name == HUMAN_HANDOVER_TOOL
    monkeypatch.setenv("ELONE_ENV", "uat")  # Not dev-only: still served outside dev
    assert registry.get(sop.sop.sop_id, sop.sop.version, 1) is not None


@pytest.mark.parametrize("mutate, match", [
    (lambda d: d.update(unexpected="x"), "Extra inputs"),
    (lambda d: d["steps"][0].update(colour="red"), "Extra inputs"),
    (lambda d: d["steps"].append({"step": 2, "manual": False, "reason": "nope"}), "manual must be true"),
    (lambda d: d["steps"].append({"step": 2, "tool": "human_handover", "op": "hand_over"}), "reserved"),
    (lambda d: d["steps"].append(dict(d["steps"][0])), "more than once"),
    (lambda d: d.update(security_reviewer_approver=OWNER), "two-person rule"),
    (lambda d: d["steps"][0]["params"].append({"param_name": "x", "source": "LLM_GUESS", "source_key": "x"}), "source"),
    (lambda d: d.update(canonical_sha256="not-a-hash"), "canonical_sha256"),
    (lambda d: d.update(steps="all"), "steps must be a list"),
    (lambda d: d.update(steps=["step one"]), "must be a mapping"),
])
def test_strict_schema_refuses_bad_binding_files(tmp_path, mutate, match):
    doc = _binding_doc(_hub_sop(), [_service_step(1)])
    mutate(doc)
    path = tmp_path / "1.0.0.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    with pytest.raises(BindingFileError, match=match):
        load_binding_file(str(path))


def test_invalid_yaml_and_non_mapping_and_oversized_files_are_refused(tmp_path, monkeypatch):
    bad = tmp_path / "bad.yaml"
    bad.write_text("steps: [unclosed", encoding="utf-8")
    with pytest.raises(BindingFileError, match="not valid YAML"):
        load_binding_file(str(bad))
    listy = tmp_path / "list.yaml"
    listy.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(BindingFileError, match="mapping"):
        load_binding_file(str(listy))
    with pytest.raises(BindingFileError, match="mapping"):
        load_approvers_file(str(listy))
    monkeypatch.setattr("agents.a2_planning.binding_files.MAX_BINDING_FILE_BYTES", 4)
    with pytest.raises(BindingFileError, match="larger than"):
        load_binding_file(str(bad))
    with pytest.raises(BindingFileError, match="Cannot read"):
        load_binding_file(str(tmp_path / "missing.yaml"))


def test_bad_approvers_file_is_refused(tmp_path):
    path = tmp_path / "APPROVERS.yaml"
    path.write_text(yaml.safe_dump({"tenants": {TENANT: {"process_owners": ["bad name!"]}}}), encoding="utf-8")
    with pytest.raises(BindingFileError, match="not a valid approver id"):
        load_approvers_file(str(path))
    root = _write_dir(tmp_path, _binding_doc(_hub_sop(), [_service_step(1)]))
    (tmp_path / "bindings" / "APPROVERS.yaml").write_text("tenants: [", encoding="utf-8")
    bset = ApprovedBindingSet.load_directory(root)
    with pytest.raises(BindingRefusedError, match="APPROVERS.yaml"):
        bset.approve_plan_bindings(_hub_sop(), BindingRegistry(register_defaults=False),
                                   build_mock_registry(hang_seconds=0.01)[0])


def test_missing_directory_and_wrong_path_and_unknown_sop_are_refused(tmp_path):
    with pytest.raises(BindingFileError, match="does not exist"):
        ApprovedBindingSet.load_directory(str(tmp_path / "nope"))
    sop = _hub_sop()
    root = _write_dir(tmp_path, _binding_doc(sop, [_service_step(1)]), _approvers_doc(), version="2.0.0")
    (tmp_path / "bindings" / "README.txt").write_text("not a binding", encoding="utf-8")
    (tmp_path / "bindings" / sop.sop.sop_id / "notes.txt").write_text("ignored", encoding="utf-8")
    bset = ApprovedBindingSet.load_directory(root)
    with pytest.raises(BindingRefusedError, match="the path must be"):
        bset.get(sop.sop.sop_id, "2.0.0")
    with pytest.raises(BindingRefusedError, match="No approved binding file"):
        bset.get(sop.sop.sop_id, "1.0.0")


def test_a_broken_file_does_not_stop_other_sops(tmp_path):
    sop = _hub_sop()
    root = _write_dir(tmp_path, _binding_doc(sop, [_service_step(1)]), _approvers_doc())
    broken = tmp_path / "bindings" / "SOP-OTHER-1"
    broken.mkdir()
    (broken / "1.0.0.yml").write_text("sop_id: [", encoding="utf-8")
    bset = ApprovedBindingSet.load_directory(root)
    with pytest.raises(BindingRefusedError, match="was refused"):
        bset.get("SOP-OTHER-1", "1.0.0")
    assert bset.get(sop.sop.sop_id, sop.sop.version).sop_id == sop.sop.sop_id


# --- rule a: the SOP must not have changed ---------------------------------------------


def test_rule_a_changed_sop_is_refused(tmp_path):
    sop = _hub_sop()
    with pytest.raises(BindingRefusedError, match="SOP changed since bindings were approved"):
        _approve(tmp_path, sop, [_service_step(1)], canonical_sha256="0" * 64)


def test_binding_file_for_another_version_is_refused(tmp_path):
    from agents.a2_planning.binding_files import validate_binding_for_sop

    sop = _hub_sop()
    bf = load_binding_file(_write_binding(tmp_path, _binding_doc(sop, [_service_step(1)], sop_version="1.0.1")))
    with pytest.raises(BindingRefusedError, match="but the Hub returned"):
        validate_binding_for_sop(bf, sop, load_approvers_file(_write_approvers(tmp_path)),
                                 build_mock_registry(hang_seconds=0.01)[0])


def _write_binding(tmp_path, doc) -> str:
    path = tmp_path / "binding.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return str(path)


def _write_approvers(tmp_path, doc=None) -> str:
    path = tmp_path / "APPROVERS_single.yaml"
    path.write_text(yaml.safe_dump(doc or _approvers_doc()), encoding="utf-8")
    return str(path)


# --- rule b: every Hub step exactly once ----------------------------------------------


def test_rule_b_missing_step_is_refused(tmp_path):
    sop = _hub_sop([_hub_step(1), _hub_step(2)])
    with pytest.raises(BindingRefusedError, match=r"missing: \[2\]"):
        _approve(tmp_path, sop, [_service_step(1)])


def test_rule_b_extra_step_is_refused(tmp_path):
    sop = _hub_sop([_hub_step(1)])
    with pytest.raises(BindingRefusedError, match=r"extra: \[2\]"):
        _approve(tmp_path, sop, [_service_step(1), _service_step(2)])


@pytest.mark.parametrize("steps, match", [
    ([], "no steps"),
    ([_hub_step(1), _hub_step(1)], "same step number twice"),
    ([{"action": "no number"}], "valid number"),
    ([{"n": True, "action": "bool"}], "valid number"),
])
def test_rule_b_malformed_hub_steps_are_refused(tmp_path, steps, match):
    sop = _hub_sop(steps)
    with pytest.raises(BindingRefusedError, match=match):
        _approve(tmp_path, sop, [_service_step(1)])


# --- rule c: approvers listed per tenant ----------------------------------------------


def test_rule_c_unlisted_process_owner_is_refused(tmp_path):
    with pytest.raises(BindingRefusedError, match="process owner 'someone.else' is not listed"):
        _approve(tmp_path, _hub_sop(), [_service_step(1)], process_owner_approver="someone.else")


def test_rule_c_unlisted_security_reviewer_is_refused(tmp_path):
    with pytest.raises(BindingRefusedError, match="security reviewer 'someone.else' is not listed"):
        _approve(tmp_path, _hub_sop(), [_service_step(1)], security_reviewer_approver="someone.else")


def test_rule_c_approvers_of_another_tenant_are_refused(tmp_path):
    with pytest.raises(BindingRefusedError, match="no approvers are listed for tenant"):
        _approve(tmp_path, _hub_sop(), [_service_step(1)], approvers=_approvers_doc(tenant="tn_other"))


def test_rule_c_missing_approvers_file_is_refused(tmp_path):
    root = _write_dir(tmp_path, _binding_doc(_hub_sop(), [_service_step(1)]), approvers=None)
    bset = ApprovedBindingSet.load_directory(root)
    with pytest.raises(BindingRefusedError, match="APPROVERS.yaml is missing"):
        bset.approve_plan_bindings(_hub_sop(), BindingRegistry(register_defaults=False),
                                   build_mock_registry(hang_seconds=0.01)[0])


def test_rule_c_check_without_approvers_object_is_refused():
    from agents.a2_planning.binding_files import check_approvers_or_raise

    bf = load_binding_file(os.path.join(REPO_ROOT, "bindings", "SOP-V1-ALPHA", "1.0.0.yaml"))
    with pytest.raises(BindingRefusedError, match="missing"):
        check_approvers_or_raise(bf, TENANT, None)


@pytest.mark.parametrize("env", ["uat", "prod"])
def test_rule_c_real_approvers_file_is_accepted_in_uat_prod(tmp_path, monkeypatch, env):
    monkeypatch.setenv("ELONE_ENV", env)
    bf, registry = _approve(tmp_path, _hub_sop(), [_service_step(1)], approvers=_approvers_doc(examples_only=False))
    assert registry.get(bf.sop_id, bf.sop_version, 1) is not None


@pytest.mark.parametrize("env", ["uat", "prod"])
def test_rule_c_example_approvers_refused_in_uat_prod(tmp_path, monkeypatch, env):
    monkeypatch.setenv("ELONE_ENV", env)
    with pytest.raises(BindingRefusedError, match="example approvers only"):
        _approve(tmp_path, _hub_sop(), [_service_step(1)])


# --- rule d: tool/op registered and authorised -----------------------------------------


def test_rule_d_unregistered_tool_is_refused(tmp_path):
    step = {"step": 1, "tool": "made_up_tool", "op": "do_it", "params": []}
    with pytest.raises(BindingRefusedError, match="UNREGISTERED_TOOL"):
        _approve(tmp_path, _hub_sop(), [step])


def test_rule_d_unregistered_operation_is_refused(tmp_path):
    step = {"step": 1, "tool": "winrm_jea", "op": "format_disk", "params": []}
    with pytest.raises(BindingRefusedError, match="UNREGISTERED_OPERATION"):
        _approve(tmp_path, _hub_sop(), [step])


def test_rule_d_scope_not_granted_is_refused(tmp_path):
    tools = build_mock_registry(hang_seconds=0.01)[0]
    tools.revoke_scopes("winrm_jea", ["service.read"])
    with pytest.raises(BindingRefusedError, match=r"TOOL_NOT_AUTHORISED \(missing scopes: service.read\)"):
        _approve(tmp_path, _hub_sop(), [_service_step(1)], tool_registry=tools)


def test_rule_d_tool_without_adapter_is_refused(tmp_path):
    tools = build_mock_registry(hang_seconds=0.01)[0]
    tools.unregister_adapter("winrm_jea")
    with pytest.raises(BindingRefusedError, match="TOOL_MISSING"):
        _approve(tmp_path, _hub_sop(), [_service_step(1)], tool_registry=tools)


# --- rule e: shell_exec only with the read-only allowlist -------------------------------


def _shell_step(command: str, op: str = "run_readonly", source: str = "SOP_CONSTANT") -> Dict[str, Any]:
    param = {"param_name": "command_template", "source": source, "source_key": "command_template"}
    if source == "SOP_CONSTANT":
        param["static_value"] = command
    return {"step": 1, "tool": "shell_exec", "op": op, "params": [
        param, {"param_name": "shell", "source": "SOP_CONSTANT", "source_key": "shell", "static_value": "powershell"}]}


@pytest.mark.parametrize("command", ["hostname", "ipconfig /all", "nslookup {{entities.hostname}}",
                                     'Get-Service -Name "Spooler"'])
def test_rule_e_allowlisted_read_only_shell_binding_is_accepted(tmp_path, command):
    bf, _ = _approve(tmp_path, _hub_sop(), [_shell_step(command)])
    assert bf.steps[0].tool == "shell_exec"


@pytest.mark.parametrize("step, match", [
    (_shell_step("Get-Date"), "SHELL_COMMAND_NOT_ALLOWLISTED"),
    (_shell_step("Restart-Service Spooler"), "SHELL_COMMAND_NOT_ALLOWLISTED"),
    (_shell_step("hostname; Remove-Item C:/x"), "SHELL_COMMAND_DENIED"),
    (_shell_step("powershell -enc AAAA"), "SHELL_COMMAND_DENIED"),
    (_shell_step("hostname", op="run_mutating"), "only use run_readonly"),
    (_shell_step("hostname", source="TICKET_ENTITY"), "SOP_CONSTANT"),
])
def test_rule_e_shell_binding_outside_the_allowlist_is_refused(tmp_path, step, match):
    with pytest.raises(BindingFileError, match=match):
        load_binding_file(_write_binding(tmp_path, _binding_doc(_hub_sop(), [step])))


# --- Part 2: Hub SOP -> planner step list ------------------------------------------------


def test_adapter_builds_md_loader_format_steps(tmp_path):
    sop = _hub_sop([_hub_step(1, "  Check   the\nPrint Spooler  "), _hub_step(2, "ok"), _hub_step(3, None)])
    bf, _ = _approve(tmp_path, sop, [_service_step(1), {"step": 2, "manual": True, "reason": "Call the user"},
                                     _service_step(3)])
    steps = build_planner_steps(sop, bf)
    assert steps[0] == {"step": 1, "title": "Check the Print Spooler", "tool": "winrm_jea", "op": "get_service",
                        "step_type": "tool_call", "execute_if": None, "parse_instruction": None,
                        "timeout_seconds": 30}
    assert steps[1]["tool"] == HUMAN_HANDOVER_TOOL and steps[1]["step_type"] == MANUAL_STEP_TYPE
    assert steps[1]["title"] == "Step 2" and steps[2]["title"] == "Step 3"


def test_adapter_keeps_hub_hash_and_reference(tmp_path):
    sop = _hub_sop()
    bf, _ = _approve(tmp_path, sop, [_service_step(1)])
    plannable = to_plannable_sop(sop, bf)
    assert plannable.canonical_sha256 == sop.canonical_sha256 and plannable.sop == sop.sop
    assert plannable.body_json["mapped_from"] == "hub_api_v1"
    assert [s["step"] for s in plannable.body_json["steps"]] == [1]


def test_adapter_refuses_a_hub_step_missing_from_the_file():
    sop = _hub_sop([_hub_step(1), _hub_step(2)])
    doc = _binding_doc(sop, [_service_step(1)])
    from agents.a2_planning.binding_files import BindingFile

    with pytest.raises(BindingRefusedError, match="no entry"):
        build_planner_steps(sop, BindingFile.model_validate(doc))


def test_planner_builds_plan_from_adapter_output_with_manual_hand_over(tmp_path):
    sop = _hub_sop([_hub_step(1, "Check the Print Spooler"), _hub_step(2, "Phone the user")])
    bf, registry = _approve(tmp_path, sop, [_service_step(1), {"step": 2, "manual": True, "reason": "Phone call"}])
    from contracts.issue import IssuePriorityEnum, IssueSourceEnum

    issue = Issue(issue_id="INC-4041", tenant_id=TENANT, raw_text="Print spooler down",
                  customer_email="user@example.test", source=IssueSourceEnum.MANUAL,
                  priority=IssuePriorityEnum.P3_MEDIUM, entities={"hostname": "PRN-SRV-01"})
    plan = DeterministicPlanner(registry=registry).build_plan(issue, to_plannable_sop(sop, bf))
    s1, s2 = plan.steps
    assert (s1.tool_name, s1.operation, s1.parameters["target_host"]) == ("winrm_jea", "get_service", "PRN-SRV-01")
    assert s2.tool_name == HUMAN_HANDOVER_TOOL and s2.step_type == MANUAL_STEP_TYPE
    assert s2.risk_level == RiskLevelEnum.LEVEL_1_READONLY and s2.requires_approval is False
    assert s2.title == "Phone the user"


# --- manual step stops the run with NEEDS_HUMAN -----------------------------------------


class _FixtureTransport:
    def __init__(self, only_alpha: bool = False):
        self.fx = _fixture()
        self.only_alpha = only_alpha

    def __call__(self, method, url, headers, body):
        path = url.split("127.0.0.1:8000", 1)[1]
        if path == "/api/v1/sops":
            body = copy.deepcopy(self.fx["GET /api/v1/sops"]["body"])
            if self.only_alpha:  # The 3 fixture SOPs are near-identical: intake would (rightly) call it ambiguous
                body["sops"] = [s for s in body["sops"] if s["sop_id"] == "SOP-V1-ALPHA"]
            return 200, body
        if path == "/api/v1/sops/SOP-V1-ALPHA":
            return 200, copy.deepcopy(self.fx["GET /api/v1/sops/{sop_id}"]["body"])
        if path == "/api/v1/sops/SOP-V1-ALPHA/status":
            return 200, copy.deepcopy(self.fx["GET /api/v1/sops/{sop_id}/status"]["body"])
        return 404, {"error_code": "not_found"}


def _bound_client(tool_registry, binding_registry, only_alpha: bool = False) -> BoundHubClient:
    fx = _fixture()
    key = fx["GET /api/v1/exec/signing-keys"]["body"]["keys"][0]
    hub = HubClient(base_url="http://127.0.0.1:8000", token_manager=StaticHubTokenManager(SecretStr("t")),
                    hub_public_key=key["public_key_hex"], hub_key_id=key["key_id"], transport=_FixtureTransport(only_alpha))
    bset = ApprovedBindingSet.load_directory(os.path.join(REPO_ROOT, "bindings"))
    return BoundHubClient(hub, TENANT, bset, binding_registry, tool_registry)


def test_run_through_fixture_hub_stops_needs_human_at_manual_step():
    from contracts.issue import IssuePriorityEnum
    from orchestrator.state_graph import ExecutionModeEnum
    from contracts.state import EngineStateEnum
    from orchestrator.runtime import EngineRuntime

    tools = build_mock_registry(hang_seconds=0.01)[0]
    bindings = BindingRegistry(register_defaults=False)
    rt = EngineRuntime(hub_client=_bound_client(tools, bindings, only_alpha=True), registry=tools,
                       binding_registry=bindings)
    res = rt.start_run(issue_id="INC-4042", tenant_id=TENANT, raw_text="Please run sop-v1-alpha v1: check the host clock",
                       priority=IssuePriorityEnum.P3_MEDIUM, requested_mode=ExecutionModeEnum.SUPERVISED,
                       requester_id="intake.bot")
    if res.workflow_state == EngineStateEnum.AWAITING_APPROVAL:
        res = rt.approve_and_resume("INC-4042", TENANT, approver_id="op.1", approver_roles=["operator"])
    assert res.workflow_state == EngineStateEnum.NEEDS_HUMAN, res.blocked_reason
    assert res.outcome.final_status == FinalStatusEnum.NEEDS_HUMAN_INTERVENTION
    step = res.step_results[0]
    assert step.status == StepStatusEnum.BLOCKED and step.error_code == "MANUAL_STEP_HANDOVER"
    assert "step 1 'Check the clock for SOP-V1-ALPHA' is a manual step" in step.message
    assert step.invocations == []
    assert any("MANUAL_STEP_HANDOVER" in r for r in res.outcome.reasons)


def test_bound_client_refuses_other_tenants_and_delegates():
    from hub_client.client import HubAuthorizationError

    tools = build_mock_registry(hang_seconds=0.01)[0]
    client = _bound_client(tools, BindingRegistry(register_defaults=False))
    with pytest.raises(HubAuthorizationError, match="not 'tenant-other'"):
        client.get_sop_by_id("SOP-V1-ALPHA", "tenant-other")
    with pytest.raises(HubAuthorizationError):
        client.list_published_sops("tenant-other")
    assert [s.sop_id for s in client.list_published_sops(TENANT)][0] == "SOP-V1-ALPHA"
    assert client.get_sop_status("SOP-V1-ALPHA")["status"] == "PUBLISHED"
    sha = _fixture()["GET /api/v1/sops/{sop_id}"]["body"]["canonical_sha256"]
    assert client.verify_sop_status("SOP-V1-ALPHA", sha)["verified"] is True
    plannable = client.get_sop_by_id("SOP-V1-ALPHA", TENANT)
    assert plannable.body_json["steps"][0]["tool"] == HUMAN_HANDOVER_TOOL


def test_bound_client_create_sop_request_delegates():
    class _Hub:
        def create_sop_request(self, *args):
            return {"args": args}

    client = BoundHubClient(_Hub(), TENANT, None, None, None)
    assert client.create_sop_request(TENANT, "INC-1", "t", "r", "req")["args"][0] == TENANT


def test_final_status_for_a_handover_block_is_needs_human():
    from contracts.execution import StepExecutionResult
    from contracts.plan import ExecutionPlan, ExecutionStep

    sop = _hub_sop()
    plan = ExecutionPlan.create(issue_id="INC-4043", sop=sop.sop, steps=[ExecutionStep(
        step_number=1, title="Phone the user", tool_name=HUMAN_HANDOVER_TOOL, operation="hand_over",
        step_type=MANUAL_STEP_TYPE)])
    res = StepExecutionResult(issue_id="INC-4043", tenant_id=TENANT, step_number=1, tool_name=HUMAN_HANDOVER_TOOL,
                              operation="hand_over", status=StepStatusEnum.BLOCKED, idempotency_key="a" * 64,
                              error_code="MANUAL_STEP_HANDOVER", message="NEEDS_HUMAN: step 1")
    outcome = decide_final_status("INC-4043", TENANT, plan, [res], [])
    assert outcome.final_status == FinalStatusEnum.NEEDS_HUMAN_INTERVENTION
