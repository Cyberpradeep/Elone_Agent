"""Retry Policy (A5).

1 attempt + up to 3 retries, exponential backoff with jitter. Only transient
failures are retried. Rejections (bad input, blocked access, bad credential)
and permanent errors (auth, not found, out of scope, invalid output) are not.
"""

import random
from typing import Callable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from contracts.execution import MAX_ATTEMPTS, InvocationOutcomeEnum
from tools.adapters.base import AdapterResult

# FAILED codes that a retry cannot fix. Anything else that FAILED or timed out is treated as transient.
NON_RETRYABLE_ERROR_CODES = frozenset({
    "AUTH_FAILED",
    "ACCESS_DENIED",
    "TARGET_OUT_OF_SCOPE",
    "SERVICE_NOT_FOUND",
    "INCIDENT_NOT_FOUND",
    "POLICY_NOT_FOUND",
    "JOB_NOT_FOUND",
    "INSTANCE_NOT_MONITORED",
    "JEA_COMMAND_NOT_ALLOWED",
    "JEA_PARAMETER_NOT_ALLOWED",
    "CREDENTIAL_KIND_UNSUPPORTED",
    "OPERATION_NOT_IMPLEMENTED",
    "OUTPUT_INVALID",  # Includes tool replies carrying injected instructions: never ask again
    "OUTPUT_TOO_LARGE",
    "ADAPTER_EXCEPTION",  # A bug in our adapter; retrying repeats it
})


class RetryPolicy(BaseModel):
    """Attempt limit, backoff and jitter for one step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_attempts: int = Field(default=MAX_ATTEMPTS, ge=1, le=MAX_ATTEMPTS)
    base_delay_seconds: float = Field(default=1.0, ge=0.0, le=60.0)
    multiplier: float = Field(default=2.0, ge=1.0, le=10.0)
    max_delay_seconds: float = Field(default=30.0, ge=0.0, le=300.0)
    jitter_ratio: float = Field(default=0.25, ge=0.0, le=1.0, description="Delay varies by +/- this fraction")

    @model_validator(mode="after")
    def _max_not_below_base(self) -> "RetryPolicy":
        if self.max_delay_seconds < self.base_delay_seconds:
            raise ValueError("max_delay_seconds cannot be lower than base_delay_seconds")
        return self

    def delay_before(self, attempt: int, rng: Callable[[], float] = random.random) -> float:
        """Seconds to wait before `attempt` (2 = first retry). Attempt 1 never waits."""
        if attempt < 1 or attempt > self.max_attempts:
            raise ValueError(f"attempt must be between 1 and {self.max_attempts}")
        if attempt == 1:
            return 0.0
        backoff = min(self.base_delay_seconds * self.multiplier ** (attempt - 2), self.max_delay_seconds)
        spread = 1.0 - self.jitter_ratio + 2.0 * self.jitter_ratio * rng()
        return round(min(backoff * spread, self.max_delay_seconds), 3)

    def is_retryable(self, result: AdapterResult) -> bool:
        """True if another attempt could succeed."""
        if result.outcome == InvocationOutcomeEnum.TIMEOUT_UNKNOWN:
            return True
        if result.outcome == InvocationOutcomeEnum.FAILED:
            return result.error_code not in NON_RETRYABLE_ERROR_CODES
        return False  # SUCCESS, REJECTED and SKIPPED are final
