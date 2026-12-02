"""Retry policy rules (target: 100% of retry rules covered)."""

from datetime import datetime

import pytest
from pydantic import ValidationError

from agents.a5_execution.retry import NON_RETRYABLE_ERROR_CODES, RetryPolicy
from contracts.execution import InvocationOutcomeEnum
from tools.adapters.base import AdapterResult


def _result(outcome, code=None):
    now = datetime.utcnow()
    return AdapterResult(tool_name="winrm_jea", operation="get_service", outcome=outcome, error_code=code,
                         output={"x": 1} if outcome == InvocationOutcomeEnum.SUCCESS else None,
                         started_at=now, finished_at=now)


def test_default_is_one_attempt_plus_three_retries():
    assert RetryPolicy().max_attempts == 4


def test_first_attempt_never_waits():
    assert RetryPolicy().delay_before(1, rng=lambda: 1.0) == 0.0


def test_exponential_backoff_without_jitter():
    policy = RetryPolicy(jitter_ratio=0.0)
    assert [policy.delay_before(a) for a in (2, 3, 4)] == [1.0, 2.0, 4.0]


def test_backoff_is_capped():
    policy = RetryPolicy(base_delay_seconds=10, multiplier=10, max_delay_seconds=15, jitter_ratio=0.0)
    assert policy.delay_before(4) == 15.0


@pytest.mark.parametrize("rng,expected", [(0.0, 0.75), (0.5, 1.0), (1.0, 1.25)])
def test_jitter_spreads_delay_within_ratio(rng, expected):
    assert RetryPolicy(jitter_ratio=0.25).delay_before(2, rng=lambda: rng) == expected


def test_jitter_never_exceeds_cap():
    policy = RetryPolicy(base_delay_seconds=4, max_delay_seconds=4, jitter_ratio=1.0)
    assert policy.delay_before(2, rng=lambda: 1.0) == 4.0


@pytest.mark.parametrize("attempt", [0, 5])
def test_attempt_out_of_range(attempt):
    with pytest.raises(ValueError):
        RetryPolicy().delay_before(attempt)


@pytest.mark.parametrize("kwargs", [{"max_attempts": 5}, {"max_attempts": 0}, {"jitter_ratio": 1.5},
                                    {"base_delay_seconds": 10, "max_delay_seconds": 5}])
def test_invalid_policies_rejected(kwargs):
    with pytest.raises(ValidationError):
        RetryPolicy(**kwargs)


def test_timeouts_are_retryable():
    assert RetryPolicy().is_retryable(_result(InvocationOutcomeEnum.TIMEOUT_UNKNOWN, "TIMEOUT"))


@pytest.mark.parametrize("code", ["HOST_UNREACHABLE", "RATE_LIMITED", "SERVICENOW_UNAVAILABLE", "BACKUP_JOB_FAILED",
                                  "MOCK_FAULT", "UPSTREAM_TIMEOUT"])
def test_transient_failures_are_retryable(code):
    assert RetryPolicy().is_retryable(_result(InvocationOutcomeEnum.FAILED, code))


@pytest.mark.parametrize("code", sorted(NON_RETRYABLE_ERROR_CODES))
def test_permanent_failures_are_not_retryable(code):
    assert not RetryPolicy().is_retryable(_result(InvocationOutcomeEnum.FAILED, code))


@pytest.mark.parametrize("outcome,code", [(InvocationOutcomeEnum.SUCCESS, None),
                                          (InvocationOutcomeEnum.REJECTED, "INPUT_INVALID"),
                                          (InvocationOutcomeEnum.REJECTED, "TOOL_MISSING")])
def test_success_and_rejections_are_final(outcome, code):
    assert not RetryPolicy().is_retryable(_result(outcome, code))
