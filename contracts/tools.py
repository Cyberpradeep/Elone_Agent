"""Tool Registry Contracts: ToolSpec and OperationSpec.

A ToolSpec describes one registered tool and the typed operations it allows.
The engine may only call an operation listed in a ToolSpec ("the AI can only
use registered tools"). Runtime state such as health, connection status and
credentials is not part of the spec; the tool registry (B2) tracks that.
"""

from typing import List, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator
from contracts.policy import RiskLevelEnum

NAME_PATTERN = r"^[a-z][a-z0-9_]{1,63}$"
MAX_TIMEOUT_SECONDS = 300  # Same ceiling as ExecutionStep.timeout_seconds
MAX_OUTPUT_BYTES_CEILING = 1_048_576  # 1 MiB hard cap on any tool response

DEFAULT_REDACT_FIELDS = ["password", "secret", "token", "api_key", "authorization", "routing_key"]


class ToolContractError(ValueError):
    """Raised when a tool or operation lookup violates the registry contract."""


class OperationSpec(BaseModel):
    """One typed operation a tool exposes, e.g. winrm_jea.restart_service."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(..., pattern=NAME_PATTERN)
    description: str = Field(..., min_length=3, max_length=500)
    read_only: bool = Field(..., description="True if the operation never changes system state")
    base_risk: RiskLevelEnum = Field(
        ...,
        description="Risk declared by the tool owner. The policy engine (A4) may raise it, never lower it.",
    )
    idempotent: bool = Field(..., description="Repeating the call with the same idempotency key is safe")
    required_scopes: List[str] = Field(default_factory=list)
    rollback_operation: Optional[str] = Field(default=None, pattern=NAME_PATTERN)
    timeout_seconds: Optional[int] = Field(
        default=None, ge=1, le=MAX_TIMEOUT_SECONDS, description="Overrides the tool default"
    )

    @model_validator(mode="after")
    def _read_only_matches_risk(self) -> "OperationSpec":
        is_level_1 = self.base_risk == RiskLevelEnum.LEVEL_1_READONLY
        if self.read_only and not is_level_1:
            raise ValueError(f"Operation '{self.name}' is read-only, so its base_risk must be Level 1")
        if not self.read_only and is_level_1:
            raise ValueError(f"Operation '{self.name}' changes state, so its base_risk cannot be Level 1")
        if self.read_only and self.rollback_operation:
            raise ValueError(f"Operation '{self.name}' is read-only and has nothing to roll back")
        return self


class ToolSpec(BaseModel):
    """A registered tool and the complete list of operations it permits."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_name: str = Field(..., pattern=NAME_PATTERN, description="Matches ExecutionStep.tool_name")
    version: str = Field(..., pattern=r"^\d+\.\d+\.\d+$")
    description: str = Field(..., min_length=3, max_length=500)
    operations: List[OperationSpec] = Field(..., min_length=1)
    default_timeout_seconds: int = Field(default=30, ge=1, le=MAX_TIMEOUT_SECONDS)
    max_output_bytes: int = Field(default=65_536, ge=1, le=MAX_OUTPUT_BYTES_CEILING)
    redact_fields: List[str] = Field(default_factory=lambda: list(DEFAULT_REDACT_FIELDS))

    @model_validator(mode="after")
    def _operations_are_consistent(self) -> "ToolSpec":
        names = [op.name for op in self.operations]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ValueError(f"Tool '{self.tool_name}' declares duplicate operations: {duplicates}")

        by_name = {op.name: op for op in self.operations}
        for op in self.operations:
            if op.rollback_operation is None:
                continue
            rollback = by_name.get(op.rollback_operation)
            if rollback is None:
                raise ValueError(
                    f"Operation '{op.name}' names rollback '{op.rollback_operation}', "
                    f"which tool '{self.tool_name}' does not declare"
                )
            if rollback.name == op.name:
                raise ValueError(f"Operation '{op.name}' cannot be its own rollback")
        return self

    def get_operation(self, operation: str) -> Optional[OperationSpec]:
        """Return the operation spec, or None if this tool does not declare it."""
        for op in self.operations:
            if op.name == operation:
                return op
        return None

    def require_operation(self, operation: str) -> OperationSpec:
        """Return the operation spec, failing closed if it is not registered."""
        op = self.get_operation(operation)
        if op is None:
            raise ToolContractError(
                f"UNREGISTERED_OPERATION: Tool '{self.tool_name}' has no operation '{operation}'"
            )
        return op

    def timeout_for(self, operation: str) -> int:
        """Effective timeout for an operation: its own override, else the tool default."""
        op = self.require_operation(operation)
        return op.timeout_seconds or self.default_timeout_seconds
