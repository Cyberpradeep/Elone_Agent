"""Tests for the pilot tool specifications in tools/registry/specs.py."""

import pytest

from agents.a4_policy.rules import get_operation_base_risk
from contracts.tools import ToolContractError, ToolSpec
from hub_client.mock_hub import MockHubService
from tools.registry.specs import (
    ALL_TOOL_SPECS,
    TOOL_SPECS_BY_NAME,
    _index_by_name,
    get_tool_spec,
)

PILOT_TOOLS = {"winrm_jea", "monitoring", "backup_api", "servicenow", "pagerduty"}
INGESTION_TOOLS = {"shell_exec", "solandra", "email", "external_tool"}
ALL_REGISTERED_TOOLS = PILOT_TOOLS | INGESTION_TOOLS

# Operations where A4's policy rules (agents/a4_policy/rules.py) disagree with the
# tool owner's base_risk. A4 takes the higher value, so these are safe but cause
# needless approvals. Remove an entry once the policy rules are updated.
KNOWN_POLICY_MISMATCHES = {
    ("backup_api", "agent_health"),  # read-only, but rules default it to Level 3
    ("servicenow", "add_work_note"),  # rules default to Level 3
    ("pagerduty", "trigger_page"),  # rules default to Level 3; paging must not wait for approval
}


def _all_operations():
    return [(spec.tool_name, op) for spec in ALL_TOOL_SPECS for op in spec.operations]


def test_registry_contains_exactly_the_registered_tools():
    assert PILOT_TOOLS.issubset(set(TOOL_SPECS_BY_NAME))
    assert set(TOOL_SPECS_BY_NAME) == ALL_REGISTERED_TOOLS
    assert all(isinstance(spec, ToolSpec) for spec in ALL_TOOL_SPECS)


def test_get_tool_spec_returns_registered_tool():
    assert get_tool_spec("winrm_jea").tool_name == "winrm_jea"


def test_unknown_tool_fails_closed():
    with pytest.raises(ToolContractError, match="UNREGISTERED_TOOL"):
        get_tool_spec("powershell_raw")


def test_duplicate_tool_registration_rejected():
    spec = get_tool_spec("monitoring")
    with pytest.raises(ToolContractError, match="DUPLICATE_TOOL"):
        _index_by_name([spec, spec])


def test_every_operation_declares_scopes():
    """Discovery (A3) checks scopes for 'tool connected but not authorised' (edge case 7)."""
    missing = [f"{t}.{op.name}" for t, op in _all_operations() if not op.required_scopes]
    assert missing == []


def test_every_operation_in_mock_hub_sops_is_registered():
    """Every tool/op the pilot SOPs use must exist, or planning would hit an unregistered tool."""
    hub = MockHubService()
    for sop_id in ("SOP-WIN-014", "SOP-NET-006", "SOP-DB-021", "SOP-BKP-003"):
        status = hub.get_sop_status(sop_id)
        payload = hub.get_sop_version(sop_id, status["version"])
        for step in payload.body_json["steps"]:
            spec = get_tool_spec(step["tool"])
            spec.require_operation(step["op"])


def test_state_changing_pilot_operations_are_not_read_only():
    for tool, op in [("winrm_jea", "restart_service"), ("winrm_jea", "flush_dns"), ("backup_api", "run_backup")]:
        assert get_tool_spec(tool).require_operation(op).read_only is False


def test_policy_rules_agree_with_tool_specs_except_known_gaps():
    """Tool base_risk and A4 policy rules must match; any new gap must be raised with Pradeep."""
    mismatches = set()
    for tool, op in _all_operations():
        if get_operation_base_risk(tool, op.name) != op.base_risk:
            mismatches.add((tool, op.name))
    assert mismatches == KNOWN_POLICY_MISMATCHES


def test_policy_never_rates_an_operation_below_its_spec():
    """A4 may raise risk above the tool's base_risk, never lower it."""
    for tool, op in _all_operations():
        assert get_operation_base_risk(tool, op.name) >= op.base_risk, f"{tool}.{op.name}"
