"""Tests for ToolRegistry access checks and invocation (edge cases 5, 6, 7)."""

import pytest

from contracts.execution import REDACTED, InvocationOutcomeEnum
from contracts.tools import ToolContractError
from tools.adapters.mock import MockWinRMJEA, build_mock_registry
from tools.registry.registry import ToolAccessStatusEnum, ToolRegistry
from tools.registry.specs import ALL_TOOL_SPECS, WINRM_JEA

GET_SPOOLER = {"name": "Spooler", "target_host": "PRN-SRV-01"}


def test_full_mock_registry_makes_every_operation_available():
    registry, _ = build_mock_registry()
    for spec in ALL_TOOL_SPECS:
        for op in spec.operations:
            assert registry.check_access(spec.tool_name, op.name).allowed, f"{spec.tool_name}.{op.name}"


def test_unregistered_tool_and_operation():
    registry, _ = build_mock_registry()
    assert registry.check_access("powershell_raw", "run").status == ToolAccessStatusEnum.UNREGISTERED_TOOL
    assert registry.check_access("winrm_jea", "format_disk").status == ToolAccessStatusEnum.UNREGISTERED_OPERATION


def test_tool_missing_edge_case_5():
    registry, _ = build_mock_registry(exclude=("winrm_jea",))
    access = registry.check_access("winrm_jea", "restart_service")
    assert access.status == ToolAccessStatusEnum.TOOL_MISSING
    assert not access.allowed


def test_tool_disconnected_edge_case_6():
    registry, adapters = build_mock_registry()
    adapters["winrm_jea"].connected = False
    assert registry.check_access("winrm_jea", "get_service").status == ToolAccessStatusEnum.TOOL_DISCONNECTED


def test_health_check_exception_counts_as_disconnected():
    registry, adapters = build_mock_registry()

    def broken():
        raise ConnectionError("down")

    adapters["monitoring"].health_check = broken
    assert registry.check_access("monitoring", "check_sql").status == ToolAccessStatusEnum.TOOL_DISCONNECTED


def test_tool_not_authorised_edge_case_7():
    registry, _ = build_mock_registry()
    registry.revoke_scopes("winrm_jea", ["service.restart"])
    access = registry.check_access("winrm_jea", "restart_service")
    assert access.status == ToolAccessStatusEnum.TOOL_NOT_AUTHORISED
    assert access.missing_scopes == ["service.restart"]
    # Read access is unaffected
    assert registry.check_access("winrm_jea", "get_service").allowed


def test_grant_scopes_restores_access():
    registry, _ = build_mock_registry()
    registry.revoke_scopes("winrm_jea", ["service.restart"])
    registry.grant_scopes("winrm_jea", ["service.restart"])
    assert registry.check_access("winrm_jea", "restart_service").allowed


@pytest.mark.parametrize(
    "setup,tool,expected",
    [
        (lambda r, a: r.unregister_adapter("winrm_jea"), "winrm_jea", "TOOL_MISSING"),
        (lambda r, a: setattr(a["winrm_jea"], "connected", False), "winrm_jea", "TOOL_DISCONNECTED"),
        (lambda r, a: r.revoke_scopes("winrm_jea", ["service.read"]), "winrm_jea", "TOOL_NOT_AUTHORISED"),
        (lambda r, a: None, "powershell_raw", "UNREGISTERED_TOOL"),
    ],
)
def test_invoke_refuses_and_never_calls_adapter(setup, tool, expected):
    registry, adapters = build_mock_registry()
    setup(registry, adapters)
    res = registry.invoke(tool, "get_service", GET_SPOOLER)
    assert res.outcome == InvocationOutcomeEnum.REJECTED
    assert res.error_code == expected
    assert adapters["winrm_jea"].calls == []


def test_rejected_invoke_still_redacts_parameters():
    registry, _ = build_mock_registry(exclude=("winrm_jea",))
    res = registry.invoke("winrm_jea", "get_service", {**GET_SPOOLER, "password": "x"})
    assert res.parameters["password"] == REDACTED


def test_invoke_runs_when_access_is_available():
    registry, _ = build_mock_registry()
    res = registry.invoke("winrm_jea", "get_service", GET_SPOOLER)
    assert res.outcome == InvocationOutcomeEnum.SUCCESS
    assert res.output["status"] == "STOPPED"


def test_register_adapter_for_unknown_tool_rejected():
    registry = ToolRegistry(specs=[s for s in ALL_TOOL_SPECS if s.tool_name != "winrm_jea"])
    with pytest.raises(ToolContractError, match="UNREGISTERED_TOOL"):
        registry.register_adapter(MockWinRMJEA())


def test_register_adapter_with_different_spec_rejected():
    registry = ToolRegistry()
    adapter = MockWinRMJEA()
    adapter.spec = WINRM_JEA.model_copy(update={"version": "9.9.9"})
    with pytest.raises(ToolContractError, match="ADAPTER_SPEC_MISMATCH"):
        registry.register_adapter(adapter)


def test_duplicate_spec_in_registry_rejected():
    with pytest.raises(ToolContractError, match="DUPLICATE_TOOL"):
        ToolRegistry(specs=[WINRM_JEA, WINRM_JEA])


def test_describe_feeds_tools_tab():
    registry, _ = build_mock_registry(exclude=("pagerduty",))
    registry.revoke_scopes("winrm_jea", ["service.restart"])
    rows = {row["tool_name"]: row for row in registry.describe()}
    assert set(rows) == {s.tool_name for s in ALL_TOOL_SPECS}
    assert rows["pagerduty"]["installed"] is False
    assert rows["winrm_jea"]["healthy"] is True
    ops = {op["name"]: op for op in rows["winrm_jea"]["operations"]}
    assert ops["restart_service"]["authorised"] is False
    assert ops["get_service"]["authorised"] is True
