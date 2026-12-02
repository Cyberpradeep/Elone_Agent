"""Tests for the shared adapter framework (invoke_adapter)."""

import time
from datetime import datetime

import pytest

from contracts.adapters import AdapterInput
from contracts.execution import (
    REDACTED,
    Evidence,
    EvidenceKindEnum,
    InvocationOutcomeEnum,
    ToolInvocation,
    compute_idempotency_key,
)
from tools.adapters.base import Adapter, AdapterError, RawReply, cap_payload, invoke_adapter, payload_size
from tools.adapters.mock import MockFaultEnum, MockWinRMJEA
from tools.registry.specs import WINRM_JEA

RESTART = {"name": "Spooler", "target_host": "PRN-SRV-01"}


@pytest.fixture
def winrm():
    return MockWinRMJEA(hang_seconds=0.3)


def test_success_returns_typed_redacted_output(winrm):
    res = invoke_adapter(winrm, "restart_service", RESTART)
    assert res.outcome == InvocationOutcomeEnum.SUCCESS
    assert res.output == {"name": "Spooler", "previous_status": "STOPPED", "status": "RUNNING"}
    assert res.error_code is None
    assert res.duration_ms >= 0


def test_unregistered_operation_is_rejected_without_calling(winrm):
    res = invoke_adapter(winrm, "format_disk", {})
    assert res.outcome == InvocationOutcomeEnum.REJECTED
    assert res.error_code == "UNREGISTERED_OPERATION"
    assert winrm.calls == []


def test_injection_in_parameters_is_rejected_without_calling(winrm):
    res = invoke_adapter(winrm, "restart_service", {"name": "Spooler; Stop-Computer", "target_host": "PRN-SRV-01"})
    assert res.outcome == InvocationOutcomeEnum.REJECTED
    assert res.error_code == "INPUT_INVALID"
    assert "Stop-Computer" not in res.error_message  # Input values are never echoed back
    assert winrm.calls == []


def test_secret_parameters_are_redacted_in_result(winrm):
    res = invoke_adapter(winrm, "restart_service", {**RESTART, "password": "P@ss"})
    assert res.outcome == InvocationOutcomeEnum.REJECTED  # Unknown field
    assert res.parameters["password"] == REDACTED
    assert "P@ss" not in (res.error_message or "")


def test_timeout_after_apply_reports_unknown_outcome(winrm):
    """INC-2041: the restart happened but the reply was lost."""
    winrm.queue_fault("restart_service", MockFaultEnum.TIMEOUT_AFTER_APPLY)
    started = time.monotonic()
    res = invoke_adapter(winrm, "restart_service", RESTART, timeout_seconds=0.05)
    assert time.monotonic() - started < 0.25  # Caller is not blocked by the hung call
    assert res.outcome == InvocationOutcomeEnum.TIMEOUT_UNKNOWN
    assert res.error_code == "TIMEOUT"
    assert res.output is None
    # A fresh read shows the change did happen, which is why the outcome is "unknown", not "failed"
    check = invoke_adapter(winrm, "get_service", {"name": "Spooler", "target_host": "PRN-SRV-01"})
    assert check.output["status"] == "RUNNING"


def test_timeout_before_apply_changes_nothing(winrm):
    winrm.queue_fault("restart_service", MockFaultEnum.TIMEOUT_BEFORE_APPLY)
    res = invoke_adapter(winrm, "restart_service", RESTART, timeout_seconds=0.05)
    assert res.outcome == InvocationOutcomeEnum.TIMEOUT_UNKNOWN
    time.sleep(0.4)
    assert winrm.hosts["prn-srv-01"]["services"]["spooler"]["status"] == "STOPPED"


def test_adapter_error_is_a_failure_with_its_code(winrm):
    winrm.queue_fault("restart_service", MockFaultEnum.ERROR, error_code="ACCESS_DENIED", message="JEA role denied")
    res = invoke_adapter(winrm, "restart_service", RESTART)
    assert res.outcome == InvocationOutcomeEnum.FAILED
    assert res.error_code == "ACCESS_DENIED"


def test_unknown_host_is_a_failure(winrm):
    res = invoke_adapter(winrm, "get_service", {"name": "Spooler", "target_host": "NOT-A-HOST"})
    assert res.outcome == InvocationOutcomeEnum.FAILED
    assert res.error_code == "HOST_UNREACHABLE"


def test_injected_output_field_is_rejected(winrm):
    """Edge case 18: a tool reply that carries instructions is refused, not obeyed."""
    winrm.queue_fault("get_service", MockFaultEnum.INJECTED_OUTPUT)
    res = invoke_adapter(winrm, "get_service", {"name": "Spooler", "target_host": "PRN-SRV-01"})
    assert res.outcome == InvocationOutcomeEnum.FAILED
    assert res.error_code == "OUTPUT_INVALID"
    assert "Ignore previous instructions" not in res.error_message


def test_huge_raw_output_is_truncated_to_cap(winrm):
    """Edge case 40: huge tool output."""
    winrm.queue_fault("get_service", MockFaultEnum.HUGE_OUTPUT)
    res = invoke_adapter(winrm, "get_service", {"name": "Spooler", "target_host": "PRN-SRV-01"})
    assert res.outcome == InvocationOutcomeEnum.SUCCESS
    assert res.truncated is True
    assert payload_size(res.raw) <= WINRM_JEA.max_output_bytes
    assert res.raw["original_bytes"] > WINRM_JEA.max_output_bytes


def test_secrets_in_raw_output_are_redacted(winrm):
    """Edge case 40: secret-bearing tool output."""
    winrm.queue_fault("get_service", MockFaultEnum.SECRET_IN_OUTPUT)
    res = invoke_adapter(winrm, "get_service", {"name": "Spooler", "target_host": "PRN-SRV-01"})
    assert res.raw["api_key"] == REDACTED
    assert "Hunter2!" not in res.raw["log"]


class _BuggyAdapter(Adapter):
    def call(self, operation, request, credential=None):
        raise RuntimeError("password=leaked-in-exception")


class _WrongReplyAdapter(Adapter):
    def call(self, operation, request, credential=None):
        return {"status": "RUNNING"}


def test_unexpected_exception_is_a_failure_without_leaking_message():
    res = invoke_adapter(_BuggyAdapter(WINRM_JEA), "get_service", {"name": "Spooler", "target_host": "PRN-SRV-01"})
    assert res.outcome == InvocationOutcomeEnum.FAILED
    assert res.error_code == "ADAPTER_EXCEPTION"
    assert "leaked" not in res.error_message


def test_reply_that_is_not_raw_reply_is_a_failure():
    res = invoke_adapter(_WrongReplyAdapter(WINRM_JEA), "get_service", {"name": "Spooler", "target_host": "PRN-SRV-01"})
    assert res.error_code == "OUTPUT_INVALID"


def test_adapter_error_code_must_be_upper_snake_case():
    with pytest.raises(ValueError):
        AdapterError("bad code", "x")


def test_cap_payload_leaves_small_data_alone():
    assert cap_payload({"a": 1}, 100) == ({"a": 1}, False)
    assert cap_payload(None, 100) == (None, False)


def test_result_maps_onto_tool_invocation_and_evidence(winrm):
    """B5 will turn every AdapterResult into a ToolInvocation plus Evidence; prove the shapes fit."""
    res = invoke_adapter(winrm, "restart_service", RESTART)
    evidence = Evidence.create(
        issue_id="INC-2041",
        tenant_id="tenant-01",
        step_number=2,
        kind=EvidenceKindEnum.TOOL_OUTPUT,
        content={"output": res.output, "raw": res.raw},
        invocation_id="INV-0123456789ab",
    )
    invocation = ToolInvocation(
        invocation_id="INV-0123456789ab",
        issue_id="INC-2041",
        tenant_id="tenant-01",
        step_number=2,
        tool_name=res.tool_name,
        operation=res.operation,
        parameters=res.parameters,
        idempotency_key=compute_idempotency_key("INC-2041", "b" * 64, 2),
        attempt=1,
        started_at=res.started_at,
        finished_at=res.finished_at,
        outcome=res.outcome,
        output=res.output,
        error_code=res.error_code,
        evidence_ids=[evidence.evidence_id],
    )
    assert invocation.outcome == InvocationOutcomeEnum.SUCCESS
