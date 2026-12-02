"""Contract tests for ToolSpec and OperationSpec (B1, piece 1)."""

import pytest
from pydantic import ValidationError

from contracts.plan import ExecutionStep
from contracts.policy import RiskLevelEnum
from contracts.tools import OperationSpec, ToolContractError, ToolSpec


def _get_service(**overrides):
    data = dict(
        name="get_service",
        description="Read a Windows service status",
        read_only=True,
        base_risk=RiskLevelEnum.LEVEL_1_READONLY,
        idempotent=True,
    )
    data.update(overrides)
    return OperationSpec(**data)


def _restart_service(**overrides):
    data = dict(
        name="restart_service",
        description="Restart a Windows service",
        read_only=False,
        base_risk=RiskLevelEnum.LEVEL_3_HIGH_MUTATION,
        idempotent=False,
        required_scopes=["service.restart"],
        timeout_seconds=60,
    )
    data.update(overrides)
    return OperationSpec(**data)


def _winrm_spec(**overrides):
    data = dict(
        tool_name="winrm_jea",
        version="1.0.0",
        description="Windows services and network via WinRM JEA",
        operations=[_get_service(), _restart_service()],
    )
    data.update(overrides)
    return ToolSpec(**data)


# --- OperationSpec ---


def test_valid_operations_build():
    assert _get_service().read_only is True
    assert _restart_service().base_risk == RiskLevelEnum.LEVEL_3_HIGH_MUTATION


def test_read_only_operation_must_be_level_1():
    with pytest.raises(ValidationError, match="must be Level 1"):
        _get_service(base_risk=RiskLevelEnum.LEVEL_2_LOW_MUTATION)


def test_state_changing_operation_cannot_be_level_1():
    with pytest.raises(ValidationError, match="cannot be Level 1"):
        _restart_service(base_risk=RiskLevelEnum.LEVEL_1_READONLY)


def test_read_only_operation_cannot_declare_rollback():
    with pytest.raises(ValidationError, match="nothing to roll back"):
        _get_service(rollback_operation="restart_service")


@pytest.mark.parametrize("bad_name", ["Restart", "restart service", "restart;rm", "r", "1restart"])
def test_operation_name_pattern_rejects_bad_names(bad_name):
    with pytest.raises(ValidationError):
        _get_service(name=bad_name)


@pytest.mark.parametrize("bad_timeout", [0, 301])
def test_operation_timeout_bounds(bad_timeout):
    with pytest.raises(ValidationError):
        _restart_service(timeout_seconds=bad_timeout)


def test_operation_spec_is_frozen_and_forbids_extra_fields():
    op = _get_service()
    with pytest.raises(ValidationError):
        op.read_only = False
    with pytest.raises(ValidationError):
        _get_service(command="Get-Service Spooler")


# --- ToolSpec ---


def test_tool_name_matches_execution_step_tool_name():
    """The registry key must be usable as ExecutionStep.tool_name without translation."""
    spec = _winrm_spec()
    step = ExecutionStep(
        step_number=2,
        title="Restart Spooler",
        tool_name=spec.tool_name,
        operation="restart_service",
        parameters={"name": "Spooler"},
        risk_level=RiskLevelEnum.LEVEL_3_HIGH_MUTATION,
    )
    assert spec.require_operation(step.operation).name == "restart_service"


def test_tool_requires_at_least_one_operation():
    with pytest.raises(ValidationError):
        _winrm_spec(operations=[])


def test_duplicate_operations_rejected():
    with pytest.raises(ValidationError, match="duplicate operations"):
        _winrm_spec(operations=[_get_service(), _get_service()])


def test_rollback_must_reference_declared_operation():
    with pytest.raises(ValidationError, match="does not declare"):
        _winrm_spec(operations=[_restart_service(rollback_operation="start_service")])


def test_operation_cannot_roll_back_to_itself():
    with pytest.raises(ValidationError, match="its own rollback"):
        _winrm_spec(operations=[_restart_service(rollback_operation="restart_service")])


def test_rollback_to_declared_operation_is_valid():
    stop = _restart_service(name="stop_service", rollback_operation="start_service")
    start = _restart_service(name="start_service")
    spec = _winrm_spec(operations=[stop, start])
    assert spec.get_operation("stop_service").rollback_operation == "start_service"


def test_unregistered_operation_fails_closed():
    spec = _winrm_spec()
    assert spec.get_operation("format_disk") is None
    with pytest.raises(ToolContractError, match="UNREGISTERED_OPERATION"):
        spec.require_operation("format_disk")


def test_timeout_for_uses_override_then_default():
    spec = _winrm_spec(default_timeout_seconds=20)
    assert spec.timeout_for("restart_service") == 60
    assert spec.timeout_for("get_service") == 20
    with pytest.raises(ToolContractError):
        spec.timeout_for("unknown_op")


@pytest.mark.parametrize("bad_size", [0, 1_048_577])
def test_max_output_bytes_bounds(bad_size):
    with pytest.raises(ValidationError):
        _winrm_spec(max_output_bytes=bad_size)


def test_default_redact_fields_cover_common_secrets():
    redact = _winrm_spec().redact_fields
    for field in ("password", "token", "secret", "api_key", "authorization"):
        assert field in redact


def test_version_must_be_semver():
    with pytest.raises(ValidationError):
        _winrm_spec(version="v1")


def test_tool_spec_round_trips_through_json():
    spec = _winrm_spec()
    restored = ToolSpec.model_validate_json(spec.model_dump_json())
    assert restored == spec
