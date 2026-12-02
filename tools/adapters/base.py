"""Adapter Framework (B2).

Every adapter (mock or real) subclasses Adapter and implements one method,
call(), which performs exactly one operation against one system. The shared
invoke_adapter() wraps every call with the same guarantees:

1. The operation must be registered in the tool's ToolSpec.
2. Parameters must pass the operation's typed input schema.
3. Real adapters get a per-step credential bound to this tool and operation;
   a missing, expired, revoked or mis-scoped credential is refused.
4. The call runs under the operation's timeout. A timeout is reported as
   TIMEOUT_UNKNOWN: the change may or may not have happened.
5. The reply is redacted, validated against the typed output schema and
   capped at the tool's max_output_bytes.

Adapters only report what happened. Retries, audit, approvals and the kill
switch belong to the executor (A5), not here.
"""

import concurrent.futures
import logging
import re
from abc import ABC, abstractmethod
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, Iterable, NamedTuple, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from contracts.adapters import AdapterInput, validate_adapter_input, validate_adapter_output
from contracts.canonical import to_canonical_json
from contracts.execution import ERROR_CODE_PATTERN, InvocationOutcomeEnum
from contracts.tools import DEFAULT_REDACT_FIELDS, ToolContractError, ToolSpec
from tools.adapters.redaction import redact_payload

if TYPE_CHECKING:
    from tools.credentials.broker import StepCredential

logger = logging.getLogger(__name__)


class AdapterError(Exception):
    """Raised by an adapter when the target system reports a failure."""

    def __init__(self, code: str, message: str):
        if not re.match(ERROR_CODE_PATTERN, code):
            raise ValueError(f"Adapter error code '{code}' must be UPPER_SNAKE_CASE")
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class AdapterTimeout(AdapterError):
    """Raised by an adapter whose own transport timed out. Reported as TIMEOUT_UNKNOWN."""


class RawReply(NamedTuple):
    """What an adapter returns: fields for the typed output, plus the raw reply kept as evidence."""

    output: Dict[str, Any]
    raw: Optional[Any] = None


class AdapterResult(BaseModel):
    """Outcome of one adapter call, already redacted, validated and size-capped."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_name: str
    operation: str
    outcome: InvocationOutcomeEnum
    parameters: Dict[str, Any] = Field(default_factory=dict)
    output: Optional[Dict[str, Any]] = None
    raw: Optional[Any] = None
    truncated: bool = False
    error_code: Optional[str] = Field(default=None, pattern=ERROR_CODE_PATTERN)
    error_message: Optional[str] = Field(default=None, max_length=2000)
    started_at: datetime
    finished_at: datetime

    @property
    def duration_ms(self) -> int:
        return int((self.finished_at - self.started_at).total_seconds() * 1000)

    @property
    def succeeded(self) -> bool:
        return self.outcome == InvocationOutcomeEnum.SUCCESS


class Adapter(ABC):
    """Base class for every tool adapter. One adapter instance serves one ToolSpec."""

    # Real adapters set this to True: the framework then refuses to call them without
    # a valid per-step credential issued for exactly this tool and operation.
    requires_credential: bool = False

    def __init__(self, spec: ToolSpec):
        self.spec = spec

    @property
    def tool_name(self) -> str:
        return self.spec.tool_name

    @abstractmethod
    def call(self, operation: str, request: AdapterInput, credential: Optional["StepCredential"] = None) -> RawReply:
        """Perform one operation. Raise AdapterError when the target reports a failure."""

    def health_check(self) -> bool:
        """True if the adapter can currently reach its system."""
        return True


def payload_size(data: Any) -> int:
    """Size in bytes of the canonical JSON form of data."""
    return len(to_canonical_json(data).encode("utf-8"))


def cap_payload(data: Any, max_bytes: int) -> Tuple[Any, bool]:
    """Return (data, False) if it fits, else a truncated preview that fits and True."""
    if data is None:
        return None, False
    size = payload_size(data)
    if size <= max_bytes:
        return data, False

    text = to_canonical_json(data)
    keep = max_bytes // 2
    while keep > 0:
        candidate = {"truncated_preview": text[:keep], "original_bytes": size}
        if payload_size(candidate) <= max_bytes:
            return candidate, True
        keep //= 2
    return {"truncated_preview": "", "original_bytes": size}, True


def summarise_validation_error(error: ValidationError) -> str:
    """Field locations and messages only. Never echo input values, which may hold secrets."""
    parts = [f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}" for err in error.errors()]
    return "; ".join(parts)[:2000]


def build_result(
    tool_name: str,
    operation: str,
    outcome: InvocationOutcomeEnum,
    params: Dict[str, Any],
    started_at: datetime,
    redact_fields: Iterable[str] = DEFAULT_REDACT_FIELDS,
    **fields: Any,
) -> AdapterResult:
    """Build an AdapterResult with redacted parameters and a finish time."""
    return AdapterResult(
        tool_name=tool_name,
        operation=operation,
        outcome=outcome,
        parameters=redact_payload(params or {}, redact_fields),
        started_at=started_at,
        finished_at=datetime.utcnow(),
        **fields,
    )


def invoke_adapter(
    adapter: Adapter,
    operation: str,
    params: Dict[str, Any],
    timeout_seconds: Optional[float] = None,
    credential: Optional["StepCredential"] = None,
) -> AdapterResult:
    """Run one operation through an adapter with validation, credentials, timeout, redaction and size caps."""
    spec = adapter.spec
    started = datetime.utcnow()

    def result(outcome: InvocationOutcomeEnum, **fields: Any) -> AdapterResult:
        return build_result(spec.tool_name, operation, outcome, params, started, spec.redact_fields, **fields)

    rejected = InvocationOutcomeEnum.REJECTED
    failed = InvocationOutcomeEnum.FAILED

    # 1. Operation must be registered
    try:
        spec.require_operation(operation)
    except ToolContractError as e:
        return result(rejected, error_code="UNREGISTERED_OPERATION", error_message=str(e))

    # 2. Parameters must pass the typed input schema
    try:
        request = validate_adapter_input(spec.tool_name, operation, params)
    except ValidationError as e:
        return result(rejected, error_code="INPUT_INVALID", error_message=summarise_validation_error(e))
    except ToolContractError as e:
        return result(rejected, error_code="NO_ADAPTER_SCHEMA", error_message=str(e))

    # 3. Credential must be present (for real adapters) and valid for this exact call
    if adapter.requires_credential and credential is None:
        return result(rejected, error_code="CREDENTIAL_MISSING", error_message="This adapter needs a per-step credential")
    if credential is not None:
        from tools.credentials.broker import CredentialError

        try:
            credential.check_for(spec.tool_name, operation)
        except CredentialError as e:
            return result(rejected, error_code=e.code, error_message=e.message[:2000])

    # 4. Call under timeout. The worker thread cannot be killed, so real adapters
    #    must also pass the timeout to their transport.
    timeout = timeout_seconds if timeout_seconds is not None else spec.timeout_for(operation)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"adapter-{spec.tool_name}")
    future = pool.submit(adapter.call, operation, request, credential)
    try:
        reply = future.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        logger.warning("Adapter %s.%s timed out after %ss; outcome unknown", spec.tool_name, operation, timeout)
        return result(
            InvocationOutcomeEnum.TIMEOUT_UNKNOWN,
            error_code="TIMEOUT",
            error_message=f"No reply within {timeout}s. The operation may or may not have been applied.",
        )
    except AdapterTimeout as e:
        logger.warning("Adapter %s.%s transport timed out; outcome unknown", spec.tool_name, operation)
        return result(
            InvocationOutcomeEnum.TIMEOUT_UNKNOWN,
            error_code=e.code,
            error_message=redact_payload(e.message, spec.redact_fields)[:2000],
        )
    except AdapterError as e:
        logger.info("Adapter %s.%s failed: %s", spec.tool_name, operation, e.code)
        return result(failed, error_code=e.code, error_message=redact_payload(e.message, spec.redact_fields)[:2000])
    except Exception as e:  # Any unexpected adapter bug is a failed call, never a success
        logger.exception("Adapter %s.%s raised an unexpected error", spec.tool_name, operation)
        return result(failed, error_code="ADAPTER_EXCEPTION", error_message=f"{type(e).__name__}"[:2000])
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    # 5. Redact, validate and cap the reply
    if not isinstance(reply, RawReply):
        return result(failed, error_code="OUTPUT_INVALID", error_message="Adapter did not return a RawReply")

    safe_output = redact_payload(reply.output, spec.redact_fields)
    try:
        typed_output = validate_adapter_output(spec.tool_name, operation, safe_output)
    except ValidationError as e:
        return result(failed, error_code="OUTPUT_INVALID", error_message=summarise_validation_error(e))

    output = typed_output.model_dump(mode="json")
    if payload_size(output) > spec.max_output_bytes:
        return result(failed, error_code="OUTPUT_TOO_LARGE", error_message="Typed output exceeds max_output_bytes")

    raw, truncated = cap_payload(redact_payload(reply.raw, spec.redact_fields), spec.max_output_bytes)
    return result(InvocationOutcomeEnum.SUCCESS, output=output, raw=raw, truncated=truncated)
