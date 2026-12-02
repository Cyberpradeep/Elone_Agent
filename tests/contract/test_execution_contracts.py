"""Contract tests for ToolInvocation and Evidence (B1, piece 3)."""

from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError

from contracts.audit import AuditEvent, AuditEventTypeEnum
from contracts.execution import (
    MAX_ATTEMPTS,
    REDACTED,
    Evidence,
    EvidenceKindEnum,
    InvocationOutcomeEnum,
    ToolInvocation,
    compute_idempotency_key,
    find_unredacted_secrets,
    new_evidence_id,
    new_invocation_id,
)

PLAN_HASH = "b" * 64
T0 = datetime(2026, 11, 24, 10, 0, 0)


def _invocation(**overrides):
    data = dict(
        invocation_id="INV-0123456789ab",
        issue_id="INC-2041",
        tenant_id="tenant-01",
        step_number=2,
        tool_name="winrm_jea",
        operation="restart_service",
        parameters={"name": "Spooler", "target_host": "PRN-SRV-01"},
        idempotency_key=compute_idempotency_key("INC-2041", PLAN_HASH, 2),
        attempt=1,
        started_at=T0,
        finished_at=T0 + timedelta(milliseconds=1500),
        outcome=InvocationOutcomeEnum.SUCCESS,
        output={"name": "Spooler", "previous_status": "STOPPED", "status": "RUNNING"},
    )
    data.update(overrides)
    return ToolInvocation(**data)


def _evidence(**overrides):
    data = dict(
        issue_id="INC-2041",
        tenant_id="tenant-01",
        step_number=2,
        kind=EvidenceKindEnum.TOOL_OUTPUT,
        content={"status": "RUNNING"},
        invocation_id="INV-0123456789ab",
    )
    data.update(overrides)
    return Evidence.create(**data)


# --- helpers ---


def test_generated_ids_match_patterns():
    assert _invocation(invocation_id=new_invocation_id()).invocation_id.startswith("INV-")
    assert _evidence(evidence_id=new_evidence_id()).evidence_id.startswith("EVD-")


def test_idempotency_key_is_stable_and_step_specific():
    k1 = compute_idempotency_key("INC-2041", PLAN_HASH, 2)
    assert k1 == compute_idempotency_key("INC-2041", PLAN_HASH, 2)
    assert k1 != compute_idempotency_key("INC-2041", PLAN_HASH, 3)
    assert k1 != compute_idempotency_key("INC-2041", "c" * 64, 2)


def test_retries_share_the_same_idempotency_key():
    first = _invocation(attempt=1, outcome=InvocationOutcomeEnum.TIMEOUT_UNKNOWN, output=None, error_code="TIMEOUT")
    retry = _invocation(attempt=2)
    assert first.idempotency_key == retry.idempotency_key


def test_find_unredacted_secrets_walks_nested_data():
    data = {"a": {"password": "x"}, "items": [{"api_key": "y"}], "token": REDACTED, "ok": "v"}
    assert find_unredacted_secrets(data) == ["a.password", "items[0].api_key"]


# --- Evidence ---


def test_evidence_create_computes_hash():
    ev = _evidence()
    assert len(ev.content_sha256) == 64
    assert Evidence.model_validate_json(ev.model_dump_json()) == ev


def test_evidence_with_tampered_content_is_rejected():
    ev = _evidence()
    data = ev.model_dump()
    data["content"] = {"status": "STOPPED"}
    with pytest.raises(ValidationError, match="EVIDENCE_HASH_MISMATCH"):
        Evidence(**data)


def test_evidence_rejects_unredacted_secret():
    with pytest.raises(ValidationError, match="UNREDACTED_SECRET"):
        _evidence(content={"connection": {"password": "hunter2"}})


def test_evidence_accepts_redacted_secret():
    assert _evidence(content={"password": REDACTED}).content["password"] == REDACTED


def test_evidence_rejects_oversized_content():
    with pytest.raises(ValidationError, match="PAYLOAD_TOO_LARGE"):
        _evidence(content={"log": "x" * 1_100_000})


def test_evidence_bad_ids_rejected():
    with pytest.raises(ValidationError):
        _evidence(issue_id="2041")
    with pytest.raises(ValidationError):
        _evidence(invocation_id="bad")


# --- ToolInvocation ---


def test_valid_success_invocation():
    inv = _invocation()
    assert inv.duration_ms == 1500
    assert inv.side_effect_possible is True


def test_success_requires_output():
    with pytest.raises(ValidationError, match="must include the typed adapter output"):
        _invocation(output=None)


def test_success_cannot_carry_error_code():
    with pytest.raises(ValidationError, match="cannot carry an error_code"):
        _invocation(error_code="ADAPTER_ERROR")


@pytest.mark.parametrize("outcome", ["FAILED", "TIMEOUT_UNKNOWN", "REJECTED"])
def test_failure_outcomes_require_error_code(outcome):
    with pytest.raises(ValidationError, match="requires an error_code"):
        _invocation(outcome=outcome, output=None)


def test_timeout_cannot_claim_output():
    with pytest.raises(ValidationError, match="result is unknown"):
        _invocation(outcome=InvocationOutcomeEnum.TIMEOUT_UNKNOWN, error_code="TIMEOUT")


def test_side_effect_flags():
    skipped = _invocation(outcome=InvocationOutcomeEnum.SKIPPED_ALREADY_DONE, output=None)
    rejected = _invocation(outcome=InvocationOutcomeEnum.REJECTED, output=None, error_code="INPUT_INVALID")
    timeout = _invocation(outcome=InvocationOutcomeEnum.TIMEOUT_UNKNOWN, output=None, error_code="TIMEOUT")
    assert skipped.side_effect_possible is False
    assert rejected.side_effect_possible is False
    assert timeout.side_effect_possible is True


@pytest.mark.parametrize("attempt", [0, MAX_ATTEMPTS + 1])
def test_attempt_bounds_match_retry_policy(attempt):
    with pytest.raises(ValidationError):
        _invocation(attempt=attempt)


def test_finished_before_started_rejected():
    with pytest.raises(ValidationError, match="earlier than started_at"):
        _invocation(finished_at=T0 - timedelta(seconds=1))


def test_in_flight_invocation_has_no_duration():
    inv = _invocation(finished_at=None)
    assert inv.duration_ms is None


def test_parameters_with_unredacted_secret_rejected():
    with pytest.raises(ValidationError, match="UNREDACTED_SECRET"):
        _invocation(parameters={"name": "Spooler", "password": "P@ss"})


def test_bad_error_code_and_tool_name_rejected():
    with pytest.raises(ValidationError):
        _invocation(outcome="FAILED", output=None, error_code="oops lower")
    with pytest.raises(ValidationError):
        _invocation(tool_name="WinRM JEA")


def test_bad_evidence_id_in_list_rejected():
    with pytest.raises(ValidationError):
        _invocation(evidence_ids=["not-an-id"])


def test_invocation_and_evidence_fit_inside_audit_event_payload():
    inv = _invocation(evidence_ids=[_evidence().evidence_id])
    event = AuditEvent.create(
        sequence_number=1,
        event_id="EVT-0123456789ab",
        event_type=AuditEventTypeEnum.TOOL_INVOKED,
        issue_id=inv.issue_id,
        tenant_id=inv.tenant_id,
        actor="a5_executor",
        payload=inv.model_dump(mode="json"),
    )
    assert event.verify_integrity()
    assert ToolInvocation.model_validate(event.payload) == inv
