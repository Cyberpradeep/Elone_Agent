"""Contract tests for VerificationResult (B1, piece 4)."""

import pytest
from pydantic import ValidationError

from contracts.audit import AuditEvent, AuditEventTypeEnum
from contracts.execution import REDACTED
from contracts.verification import (
    VerificationMethodEnum,
    VerificationResult,
    VerificationStatusEnum,
)


def _result(**overrides):
    data = dict(
        issue_id="INC-2041",
        tenant_id="tenant-01",
        step_number=2,
        invocation_id="INV-0123456789ab",
        status=VerificationStatusEnum.PASSED,
        method=VerificationMethodEnum.INDEPENDENT_READ,
        expected_state={"status": "RUNNING"},
        observed_state={"status": "RUNNING", "start_type": "AUTOMATIC"},
        settle_seconds=5.0,
        observation_window_seconds=30.0,
        evidence_ids=["EVD-0123456789ab"],
        summary="Spooler is running after restart",
    )
    data.update(overrides)
    return VerificationResult(**data)


def test_valid_pass():
    result = _result()
    assert result.passed is True
    assert result.mismatches == {}


def test_pass_with_mismatch_is_blocked():
    """Edge case 24: tool said success but the service is still stopped."""
    with pytest.raises(ValidationError, match="FALSE_SUCCESS_BLOCKED"):
        _result(observed_state={"status": "STOPPED"})


def test_pass_with_missing_observed_key_is_blocked():
    with pytest.raises(ValidationError, match="FALSE_SUCCESS_BLOCKED"):
        _result(observed_state={})


def test_pass_without_evidence_is_blocked():
    with pytest.raises(ValidationError, match="must reference evidence"):
        _result(evidence_ids=[])


def test_pass_without_expected_state_is_blocked():
    with pytest.raises(ValidationError, match="must state what was expected"):
        _result(expected_state={})


def test_valid_fail_reports_mismatches():
    result = _result(status=VerificationStatusEnum.FAILED, observed_state={"status": "STOPPED"})
    assert result.passed is False
    assert result.mismatches == {"status": ("RUNNING", "STOPPED")}


def test_fail_without_any_difference_is_rejected():
    with pytest.raises(ValidationError, match="at least one difference"):
        _result(status=VerificationStatusEnum.FAILED)


def test_inconclusive_needs_no_evidence_and_is_not_a_pass():
    result = _result(
        status=VerificationStatusEnum.INCONCLUSIVE,
        expected_state={},
        observed_state={},
        evidence_ids=[],
        summary="Target unreachable during observation window",
    )
    assert result.passed is False


def test_observed_state_secret_must_be_redacted():
    with pytest.raises(ValidationError, match="UNREDACTED_SECRET"):
        _result(observed_state={"status": "RUNNING", "api_key": "abc"})
    assert _result(observed_state={"status": "RUNNING", "api_key": REDACTED}).passed


@pytest.mark.parametrize("field,value", [("settle_seconds", -1), ("observation_window_seconds", 3601)])
def test_timing_bounds(field, value):
    with pytest.raises(ValidationError):
        _result(**{field: value})


def test_result_is_frozen():
    result = _result()
    with pytest.raises(ValidationError):
        result.status = VerificationStatusEnum.FAILED


def test_result_fits_inside_audit_event_payload():
    result = _result()
    event = AuditEvent.create(
        sequence_number=2,
        event_id="EVT-0123456789ac",
        event_type=AuditEventTypeEnum.STEP_VERIFIED,
        issue_id=result.issue_id,
        tenant_id=result.tenant_id,
        actor="a6_verifier",
        payload=result.model_dump(mode="json"),
    )
    assert event.verify_integrity()
    assert VerificationResult.model_validate(event.payload) == result
