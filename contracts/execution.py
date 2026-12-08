"""Tool Invocation and Evidence Contracts.

ToolInvocation records one adapter call made by the executor (A5): what was
called, which attempt it was, how long it took and what happened. Evidence
holds captured proof (state before, tool output, state after) that the live
terminal and the Report tab show per step.

Both models refuse unredacted secrets: any key that looks like a secret must
hold the REDACTED marker. This is a safety net behind adapter redaction (B2).
"""

import uuid
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from typing_extensions import Annotated
from contracts.canonical import compute_canonical_hash, to_canonical_json
from contracts.tools import DEFAULT_REDACT_FIELDS, NAME_PATTERN

REDACTED = "[REDACTED]"
MAX_ATTEMPTS = 4  # Retry policy: 1 attempt + 3 retries
MAX_PAYLOAD_BYTES = 1_048_576  # Same 1 MiB ceiling as ToolSpec.max_output_bytes

ISSUE_ID_PATTERN = r"^INC-\d{4,8}$"
INVOCATION_ID_PATTERN = r"^INV-[a-f0-9]{8,16}$"
EVIDENCE_ID_PATTERN = r"^EVD-[a-f0-9]{8,16}$"
SHA256_PATTERN = r"^[a-f0-9]{64}$"
ERROR_CODE_PATTERN = r"^[A-Z][A-Z0-9_]{2,63}$"

EvidenceId = Annotated[str, Field(pattern=EVIDENCE_ID_PATTERN)]


def new_invocation_id() -> str:
    return f"INV-{uuid.uuid4().hex[:12]}"


def new_evidence_id() -> str:
    return f"EVD-{uuid.uuid4().hex[:12]}"


def compute_idempotency_key(issue_id: str, plan_hash: str, step_number: int) -> str:
    """Stable key for one step of one approved plan. Identical across retries,
    so a target that honours it can ignore a repeated call."""
    return compute_canonical_hash({"issue": issue_id, "plan": plan_hash, "step": step_number})


def find_unredacted_secrets(data: Any, path: str = "") -> List[str]:
    """Return the paths of secret-looking keys whose value is not REDACTED (or None)."""
    found: List[str] = []
    if isinstance(data, dict):
        for key, value in data.items():
            key_path = f"{path}.{key}" if path else str(key)
            is_secret_key = any(marker in str(key).lower() for marker in DEFAULT_REDACT_FIELDS)
            if is_secret_key and value not in (REDACTED, None):
                found.append(key_path)
            else:
                found.extend(find_unredacted_secrets(value, key_path))
    elif isinstance(data, list):
        for index, item in enumerate(data):
            found.extend(find_unredacted_secrets(item, f"{path}[{index}]"))
    return found


def check_safe_payload(data: Any, field_name: str) -> Any:
    """Reject payloads that leak secrets or exceed the size ceiling."""
    if data is None:
        return data
    leaks = find_unredacted_secrets(data)
    if leaks:
        raise ValueError(f"UNREDACTED_SECRET in {field_name}: {leaks}")
    size = len(to_canonical_json(data).encode("utf-8"))
    if size > MAX_PAYLOAD_BYTES:
        raise ValueError(f"PAYLOAD_TOO_LARGE in {field_name}: {size} bytes > {MAX_PAYLOAD_BYTES}")
    return data


class EvidenceKindEnum(str, Enum):
    PRE_STATE = "PRE_STATE"  # State read before a change (side-effect and already-done checks)
    TOOL_OUTPUT = "TOOL_OUTPUT"  # The adapter's typed reply
    POST_STATE = "POST_STATE"  # State read after a change by the verifier
    ERROR = "ERROR"  # Error details from a failed or timed-out call


class Evidence(BaseModel):
    """Captured, redacted and hashed proof attached to a step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    evidence_id: EvidenceId
    issue_id: str = Field(..., pattern=ISSUE_ID_PATTERN)
    tenant_id: str = Field(..., min_length=3, max_length=64)
    step_number: int = Field(..., ge=1)
    invocation_id: Optional[str] = Field(default=None, pattern=INVOCATION_ID_PATTERN)
    kind: EvidenceKindEnum
    content: Dict[str, Any]
    content_sha256: str = Field(..., pattern=SHA256_PATTERN)
    truncated: bool = Field(default=False, description="True if the adapter cut the output to max_output_bytes")
    captured_at: datetime = Field(default_factory=datetime.utcnow)

    @field_validator("content")
    @classmethod
    def _content_is_safe(cls, value: Dict[str, Any]) -> Dict[str, Any]:
        return check_safe_payload(value, "content")

    @model_validator(mode="after")
    def _hash_matches_content(self) -> "Evidence":
        if compute_canonical_hash(self.content) != self.content_sha256:
            raise ValueError(f"EVIDENCE_HASH_MISMATCH: content of {self.evidence_id} does not match its hash")
        return self

    @classmethod
    def create(
        cls,
        issue_id: str,
        tenant_id: str,
        step_number: int,
        kind: EvidenceKindEnum,
        content: Dict[str, Any],
        invocation_id: Optional[str] = None,
        truncated: bool = False,
        evidence_id: Optional[str] = None,
    ) -> "Evidence":
        """Build evidence with a fresh ID and the content hash computed for you."""
        return cls(
            evidence_id=evidence_id or new_evidence_id(),
            issue_id=issue_id,
            tenant_id=tenant_id,
            step_number=step_number,
            invocation_id=invocation_id,
            kind=kind,
            content=content,
            content_sha256=compute_canonical_hash(content),
            truncated=truncated,
        )


class InvocationOutcomeEnum(str, Enum):
    SUCCESS = "SUCCESS"  # Adapter returned a valid typed output
    FAILED = "FAILED"  # Adapter returned an error
    TIMEOUT_UNKNOWN = "TIMEOUT_UNKNOWN"  # No reply in time; the change may or may not have happened
    REJECTED = "REJECTED"  # Never sent: input validation or a pre-check refused it
    SKIPPED_ALREADY_DONE = "SKIPPED_ALREADY_DONE"  # Pre-state already correct; nothing sent


OUTCOMES_REQUIRING_ERROR = {
    InvocationOutcomeEnum.FAILED,
    InvocationOutcomeEnum.TIMEOUT_UNKNOWN,
    InvocationOutcomeEnum.REJECTED,
}


class ToolInvocation(BaseModel):
    """The record of one adapter call attempt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    invocation_id: str = Field(..., pattern=INVOCATION_ID_PATTERN)
    issue_id: str = Field(..., pattern=ISSUE_ID_PATTERN)
    tenant_id: str = Field(..., min_length=3, max_length=64)
    step_number: int = Field(..., ge=1)
    tool_name: str = Field(..., pattern=NAME_PATTERN)
    operation: str = Field(..., pattern=NAME_PATTERN)
    parameters: Dict[str, Any] = Field(default_factory=dict, description="Validated, redacted inputs")
    idempotency_key: str = Field(..., pattern=SHA256_PATTERN)
    attempt: int = Field(..., ge=1, le=MAX_ATTEMPTS)
    started_at: datetime
    finished_at: Optional[datetime] = None
    outcome: InvocationOutcomeEnum
    output: Optional[Dict[str, Any]] = Field(default=None, description="Typed adapter output as JSON")
    error_code: Optional[str] = Field(default=None, pattern=ERROR_CODE_PATTERN)
    error_message: Optional[str] = Field(default=None, max_length=2000)
    evidence_ids: List[EvidenceId] = Field(default_factory=list)

    @field_validator("parameters", "output")
    @classmethod
    def _payload_is_safe(cls, value: Optional[Dict[str, Any]], info) -> Optional[Dict[str, Any]]:
        return check_safe_payload(value, info.field_name)

    @model_validator(mode="after")
    def _outcome_is_consistent(self) -> "ToolInvocation":
        if self.finished_at is not None and self.finished_at < self.started_at:
            raise ValueError("finished_at cannot be earlier than started_at")

        if self.outcome in OUTCOMES_REQUIRING_ERROR and not self.error_code:
            raise ValueError(f"Outcome {self.outcome.value} requires an error_code")
        if self.outcome not in OUTCOMES_REQUIRING_ERROR and self.error_code:
            raise ValueError(f"Outcome {self.outcome.value} cannot carry an error_code")

        if self.outcome == InvocationOutcomeEnum.SUCCESS and self.output is None:
            raise ValueError("A SUCCESS invocation must include the typed adapter output")
        if self.outcome == InvocationOutcomeEnum.TIMEOUT_UNKNOWN and self.output is not None:
            raise ValueError("A TIMEOUT_UNKNOWN invocation cannot have output: the result is unknown")
        return self

    @property
    def duration_ms(self) -> Optional[int]:
        if self.finished_at is None:
            return None
        return int((self.finished_at - self.started_at).total_seconds() * 1000)

    @property
    def side_effect_possible(self) -> bool:
        """True if the target may have changed, so the executor must re-read state before any retry."""
        return self.outcome in {
            InvocationOutcomeEnum.SUCCESS,
            InvocationOutcomeEnum.FAILED,
            InvocationOutcomeEnum.TIMEOUT_UNKNOWN,
        }


class StepStatusEnum(str, Enum):
    SUCCEEDED = "SUCCEEDED"  # The change (or read) happened; output holds the result
    SKIPPED_ALREADY_DONE = "SKIPPED_ALREADY_DONE"  # State was already correct; nothing was sent
    SKIPPED_CONDITION = "SKIPPED_CONDITION"  # Precondition (execute_if) evaluated to false; step skipped cleanly
    FAILED = "FAILED"  # Attempts used up, or a non-retryable error
    BLOCKED = "BLOCKED"  # A pre-check refused the step; nothing was sent
    STOPPED = "STOPPED"  # Kill switch or cancel stopped the step at a safe point
    OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"  # A change may have happened and could not be confirmed: needs a human


STATUSES_REQUIRING_ERROR = {
    StepStatusEnum.FAILED,
    StepStatusEnum.BLOCKED,
    StepStatusEnum.STOPPED,
    StepStatusEnum.OUTCOME_UNKNOWN,
}


class StepExecutionResult(BaseModel):
    """What the executor (A5) reports to the orchestrator for one plan step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    issue_id: str = Field(..., pattern=ISSUE_ID_PATTERN)
    tenant_id: str = Field(..., min_length=3, max_length=64)
    step_number: int = Field(..., ge=1)
    tool_name: str
    operation: str
    status: StepStatusEnum
    idempotency_key: str = Field(..., pattern=SHA256_PATTERN)
    invocations: List[ToolInvocation] = Field(default_factory=list)
    evidence: List[Evidence] = Field(default_factory=list)
    output: Optional[Dict[str, Any]] = None
    error_code: Optional[str] = Field(default=None, pattern=ERROR_CODE_PATTERN)
    message: str = Field(default="", max_length=2000)

    @field_validator("output")
    @classmethod
    def _output_is_safe(cls, value: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        return check_safe_payload(value, "output")

    @model_validator(mode="after")
    def _status_is_consistent(self) -> "StepExecutionResult":
        if self.status in STATUSES_REQUIRING_ERROR and not self.error_code:
            raise ValueError(f"Status {self.status.value} requires an error_code")
        if self.status == StepStatusEnum.SUCCEEDED and self.output is None:
            raise ValueError("A SUCCEEDED step must include its output")
        if self.status in {
            StepStatusEnum.BLOCKED,
            StepStatusEnum.SKIPPED_ALREADY_DONE,
            StepStatusEnum.SKIPPED_CONDITION,
        } and any(
            inv.side_effect_possible for inv in self.invocations
        ):
            raise ValueError(f"A {self.status.value} step cannot include a call that may have changed state")
        return self

    @property
    def attempts(self) -> int:
        return len(self.invocations)

    @property
    def succeeded(self) -> bool:
        return self.status in {
            StepStatusEnum.SUCCEEDED,
            StepStatusEnum.SKIPPED_ALREADY_DONE,
            StepStatusEnum.SKIPPED_CONDITION,
        }
