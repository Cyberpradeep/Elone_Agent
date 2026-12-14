"""Tool Registry (B2).

Holds the registered ToolSpecs, the adapter installed for each tool and the
scopes the engine has been granted. check_access() answers the questions
discovery (A3) asks before any step runs:

- Is the tool registered, and does it have this operation?
- Is an adapter installed?                    (edge case 5: tool missing)
- Is the adapter reachable?                   (edge case 6: disconnected)
- Do we hold every scope the operation needs? (edge case 7: not authorised)

invoke() refuses any call that fails these checks.
"""

import logging
import threading
from datetime import datetime
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Set

from pydantic import BaseModel, ConfigDict, Field

from contracts.execution import InvocationOutcomeEnum
from contracts.tools import DEFAULT_REDACT_FIELDS, ToolContractError, ToolSpec
from shared.environment import require_dev
from tools.adapters.base import Adapter, AdapterResult, build_result, invoke_adapter
from tools.registry.specs import ALL_TOOL_SPECS

logger = logging.getLogger(__name__)


class ToolAccessStatusEnum(str, Enum):
    AVAILABLE = "AVAILABLE"
    UNREGISTERED_TOOL = "UNREGISTERED_TOOL"
    UNREGISTERED_OPERATION = "UNREGISTERED_OPERATION"
    TOOL_MISSING = "TOOL_MISSING"
    TOOL_DISCONNECTED = "TOOL_DISCONNECTED"
    TOOL_NOT_AUTHORISED = "TOOL_NOT_AUTHORISED"


class ToolAccess(BaseModel):
    """Answer to 'may the engine call tool.operation right now?'"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_name: str
    operation: str
    status: ToolAccessStatusEnum
    missing_scopes: List[str] = Field(default_factory=list)
    message: str
    checked_at: datetime = Field(default_factory=datetime.utcnow)

    @property
    def allowed(self) -> bool:
        return self.status == ToolAccessStatusEnum.AVAILABLE


class ToolRegistry:
    """Registered tools, their installed adapters and granted scopes."""

    def __init__(self, specs: Optional[Iterable[ToolSpec]] = None):
        self._specs: Dict[str, ToolSpec] = {}
        for spec in specs if specs is not None else ALL_TOOL_SPECS:
            if spec.tool_name in self._specs:
                raise ToolContractError(f"DUPLICATE_TOOL: '{spec.tool_name}' is registered twice")
            self._specs[spec.tool_name] = spec
        self._adapters: Dict[str, Adapter] = {}
        self._scopes: Dict[str, Set[str]] = {}
        self._lock = threading.Lock()

    # --- registration ---

    def register_adapter(self, adapter: Adapter, granted_scopes: Iterable[str] = ()) -> None:
        """Install an adapter for a registered tool and record the scopes granted to it."""
        if getattr(adapter, "dev_only", False):
            require_dev(f"{type(adapter).__name__} adapter")
        spec = self.get_spec(adapter.tool_name)
        if adapter.spec != spec:
            raise ToolContractError(
                f"ADAPTER_SPEC_MISMATCH: adapter for '{adapter.tool_name}' was built for a different ToolSpec"
            )
        with self._lock:
            self._adapters[spec.tool_name] = adapter
            self._scopes[spec.tool_name] = set(granted_scopes)

    def unregister_adapter(self, tool_name: str) -> None:
        with self._lock:
            self._adapters.pop(tool_name, None)
            self._scopes.pop(tool_name, None)

    def grant_scopes(self, tool_name: str, scopes: Iterable[str]) -> None:
        self.get_spec(tool_name)
        with self._lock:
            self._scopes.setdefault(tool_name, set()).update(scopes)

    def revoke_scopes(self, tool_name: str, scopes: Iterable[str]) -> None:
        with self._lock:
            self._scopes.get(tool_name, set()).difference_update(scopes)

    # --- lookup ---

    def get_spec(self, tool_name: str) -> ToolSpec:
        spec = self._specs.get(tool_name)
        if spec is None:
            raise ToolContractError(f"UNREGISTERED_TOOL: '{tool_name}' is not in the tool registry")
        return spec

    def get_adapter(self, tool_name: str) -> Optional[Adapter]:
        with self._lock:
            return self._adapters.get(tool_name)

    @property
    def tool_names(self) -> List[str]:
        return sorted(self._specs)

    # --- checks ---

    def _is_healthy(self, adapter: Adapter) -> bool:
        try:
            return bool(adapter.health_check())
        except Exception:
            logger.exception("Health check failed for %s", adapter.tool_name)
            return False

    def check_access(self, tool_name: str, operation: str) -> ToolAccess:
        """Check registration, installation, health and scopes for one operation."""

        def access(status: ToolAccessStatusEnum, message: str, missing: Iterable[str] = ()) -> ToolAccess:
            return ToolAccess(
                tool_name=tool_name, operation=operation, status=status, message=message, missing_scopes=sorted(missing)
            )

        spec = self._specs.get(tool_name)
        if spec is None:
            return access(ToolAccessStatusEnum.UNREGISTERED_TOOL, f"'{tool_name}' is not a registered tool")
        op_spec = spec.get_operation(operation)
        if op_spec is None:
            return access(ToolAccessStatusEnum.UNREGISTERED_OPERATION, f"'{tool_name}' has no operation '{operation}'")

        adapter = self.get_adapter(tool_name)
        if adapter is None:
            return access(ToolAccessStatusEnum.TOOL_MISSING, f"No adapter is installed for '{tool_name}'")
        if not self._is_healthy(adapter):
            return access(ToolAccessStatusEnum.TOOL_DISCONNECTED, f"'{tool_name}' is installed but not reachable")

        with self._lock:
            granted = set(self._scopes.get(tool_name, set()))
        missing = set(op_spec.required_scopes) - granted
        if missing:
            return access(
                ToolAccessStatusEnum.TOOL_NOT_AUTHORISED,
                f"'{tool_name}.{operation}' needs scopes the engine does not hold",
                missing,
            )
        return access(ToolAccessStatusEnum.AVAILABLE, "Tool is installed, reachable and authorised")

    # --- calls ---

    def invoke(
        self,
        tool_name: str,
        operation: str,
        params: Dict[str, Any],
        timeout_seconds: Optional[float] = None,
        credential: Optional[Any] = None,
    ) -> AdapterResult:
        """Check access, then run the operation through the adapter framework.

        credential: a StepCredential from the CredentialBroker. Required by real adapters.
        """
        access = self.check_access(tool_name, operation)
        if not access.allowed:
            spec = self._specs.get(tool_name)
            return build_result(
                tool_name,
                operation,
                InvocationOutcomeEnum.REJECTED,
                params,
                datetime.utcnow(),
                redact_fields=spec.redact_fields if spec else DEFAULT_REDACT_FIELDS,
                error_code=access.status.value,
                error_message=access.message,
            )
        return invoke_adapter(
            self.get_adapter(tool_name), operation, params, timeout_seconds=timeout_seconds, credential=credential
        )

    # --- console ---

    def describe(self) -> List[Dict[str, Any]]:
        """Tool registry view for the console Tools tab."""
        rows: List[Dict[str, Any]] = []
        for name in self.tool_names:
            spec = self._specs[name]
            adapter = self.get_adapter(name)
            with self._lock:
                granted = set(self._scopes.get(name, set()))
            rows.append(
                {
                    "tool_name": name,
                    "version": spec.version,
                    "description": spec.description,
                    "installed": adapter is not None,
                    "healthy": adapter is not None and self._is_healthy(adapter),
                    "operations": [
                        {
                            "name": op.name,
                            "read_only": op.read_only,
                            "base_risk": int(op.base_risk),
                            "required_scopes": list(op.required_scopes),
                            "authorised": set(op.required_scopes) <= granted,
                        }
                        for op in spec.operations
                    ],
                }
            )
        return rows
