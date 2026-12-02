"""Verification Result Contract.

The verifier (A6) checks each step through an independent read path, not the
adapter's own reply. The contract blocks false successes: a PASSED result must
carry evidence and an observed state that matches every expected key.
"""

from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from contracts.execution import (
    INVOCATION_ID_PATTERN,
    ISSUE_ID_PATTERN,
    Evidence,
    EvidenceId,
    check_safe_payload,
)


class VerificationStatusEnum(str, Enum):
    PASSED = "PASSED"  # Observed state matches expected state
    FAILED = "FAILED"  # Observed state differs from expected state
    INCONCLUSIVE = "INCONCLUSIVE"  # State could not be read; treated as not passed


class VerificationMethodEnum(str, Enum):
    INDEPENDENT_READ = "INDEPENDENT_READ"  # Separate read-only call, e.g. get_service after restart_service
    MONITORING_QUERY = "MONITORING_QUERY"  # Read from the monitoring API instead of the target


class VerificationResult(BaseModel):
    """Outcome of independently verifying one executed step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    issue_id: str = Field(..., pattern=ISSUE_ID_PATTERN)
    tenant_id: str = Field(..., min_length=3, max_length=64)
    step_number: int = Field(..., ge=1)
    invocation_id: Optional[str] = Field(default=None, pattern=INVOCATION_ID_PATTERN)
    status: VerificationStatusEnum
    method: VerificationMethodEnum
    expected_state: Dict[str, Any] = Field(default_factory=dict)
    observed_state: Dict[str, Any] = Field(default_factory=dict)
    settle_seconds: float = Field(default=0.0, ge=0.0, le=600.0, description="Wait before the first read")
    observation_window_seconds: float = Field(default=0.0, ge=0.0, le=3600.0, description="How long state was watched")
    checked_at: datetime = Field(default_factory=datetime.utcnow)
    evidence_ids: List[EvidenceId] = Field(default_factory=list)
    summary: str = Field(..., min_length=3, max_length=2000)

    @field_validator("expected_state", "observed_state")
    @classmethod
    def _state_is_safe(cls, value: Dict[str, Any], info) -> Dict[str, Any]:
        return check_safe_payload(value, info.field_name)

    @model_validator(mode="after")
    def _status_is_backed_by_evidence(self) -> "VerificationResult":
        if self.status == VerificationStatusEnum.INCONCLUSIVE:
            return self

        if not self.expected_state:
            raise ValueError(f"A {self.status.value} result must state what was expected")
        if not self.evidence_ids:
            raise ValueError(f"A {self.status.value} result must reference evidence")

        mismatches = self.mismatches
        if self.status == VerificationStatusEnum.PASSED and mismatches:
            raise ValueError(f"FALSE_SUCCESS_BLOCKED: observed state differs from expected on {sorted(mismatches)}")
        if self.status == VerificationStatusEnum.FAILED and not mismatches:
            raise ValueError("A FAILED result must show at least one difference between expected and observed")
        return self

    @property
    def passed(self) -> bool:
        return self.status == VerificationStatusEnum.PASSED

    @property
    def mismatches(self) -> Dict[str, Tuple[Any, Any]]:
        """Expected keys whose observed value differs (missing counts as different)."""
        return _mismatches(self.expected_state, self.observed_state)


def _mismatches(expected_state: Dict[str, Any], observed_state: Dict[str, Any]) -> Dict[str, Tuple[Any, Any]]:
    missing = object()
    result: Dict[str, Tuple[Any, Any]] = {}
    for key, expected in expected_state.items():
        observed = observed_state.get(key, missing)
        if observed is missing or observed != expected:
            result[key] = (expected, None if observed is missing else observed)
    return result


class StepVerification(BaseModel):
    """Verification outcome for one step. `result` is None when no verification is required."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_number: int = Field(..., ge=1)
    required: bool
    reason: str = Field(..., min_length=3, max_length=500)
    result: Optional[VerificationResult] = None
    evidence: List[Evidence] = Field(default_factory=list)

    @model_validator(mode="after")
    def _required_has_result(self) -> "StepVerification":
        if self.required and self.result is None:
            raise ValueError("A required verification must have a result")
        if not self.required and self.result is not None:
            raise ValueError("A verification that is not required cannot have a result")
        return self

    @property
    def verified(self) -> bool:
        """True if verification passed or was not required."""
        return not self.required or (self.result is not None and self.result.passed)


class FinalStatusEnum(str, Enum):
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    NEEDS_HUMAN_INTERVENTION = "NEEDS_HUMAN_INTERVENTION"
    BLOCKED = "BLOCKED"
    STOPPED = "STOPPED"


class RunOutcome(BaseModel):
    """Final status of a run, decided by fixed rules. The LLM summary never changes it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    issue_id: str = Field(..., pattern=ISSUE_ID_PATTERN)
    tenant_id: str = Field(..., min_length=3, max_length=64)
    plan_hash: Optional[str] = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    final_status: FinalStatusEnum
    reasons: List[str] = Field(default_factory=list)
    next_action: str = Field(..., min_length=3, max_length=500)
    escalate: bool
    steps_total: int = Field(..., ge=0)
    steps_succeeded: int = Field(..., ge=0)
    steps_verified: int = Field(..., ge=0)
    evidence_ids: List[EvidenceId] = Field(default_factory=list)
    decided_at: datetime = Field(default_factory=datetime.utcnow)

    @model_validator(mode="after")
    def _success_is_clean(self) -> "RunOutcome":
        if self.final_status == FinalStatusEnum.SUCCESS:
            if self.reasons:
                raise ValueError("A SUCCESS outcome cannot carry failure reasons")
            if self.escalate:
                raise ValueError("A SUCCESS outcome cannot escalate")
            if self.steps_succeeded != self.steps_total or self.steps_verified != self.steps_total:
                raise ValueError("FALSE_SUCCESS_BLOCKED: every step must succeed and be verified")
        elif not self.reasons:
            raise ValueError(f"A {self.final_status.value} outcome must give at least one reason")
        return self
