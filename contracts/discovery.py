"""Tool Discovery Contracts (A3, shared with the orchestrator).

DiscoveryReport is what tool discovery (A3) hands the orchestrator before a
plan runs: for every step, whether its tool is available and authorised,
whether its target is a known in-scope CMDB item, and which resource it would
lock. ResourceLease is the lock a run holds on a resource while it changes it.
"""

from datetime import datetime
from enum import Enum
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field

from contracts.execution import ISSUE_ID_PATTERN
from contracts.policy import EnvironmentEnum
from contracts.tools import NAME_PATTERN

ENVIRONMENT_RANK = {
    EnvironmentEnum.DEV: 0,
    EnvironmentEnum.TEST: 1,
    EnvironmentEnum.STAGING: 2,
    EnvironmentEnum.PROD: 3,
}


class TargetStatusEnum(str, Enum):
    RESOLVED = "RESOLVED"  # Known CMDB item, in scope for the engine
    NOT_APPLICABLE = "NOT_APPLICABLE"  # Operation has no host target (e.g. ServiceNow, PagerDuty)
    UNRESOLVED = "UNRESOLVED"  # Target is a placeholder that is not known at discovery time
    NOT_IN_INVENTORY = "NOT_IN_INVENTORY"  # Edge case 38: target not in this tenant's CMDB
    OUT_OF_SCOPE = "OUT_OF_SCOPE"  # Edge case 38: in CMDB, but the engine may not manage it
    OS_MISMATCH = "OS_MISMATCH"  # Tool cannot act on this kind of host


TARGET_OK = {TargetStatusEnum.RESOLVED, TargetStatusEnum.NOT_APPLICABLE}


class StepDiscovery(BaseModel):
    """Discovery outcome for one plan step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_number: int = Field(..., ge=1)
    tool_name: str
    operation: str
    read_only: bool
    tool_status: str = Field(..., description="ToolAccessStatusEnum value from the tool registry")
    missing_scopes: List[str] = Field(default_factory=list)
    target: Optional[str] = None
    target_status: TargetStatusEnum
    target_environment: Optional[EnvironmentEnum] = None
    resource_key: Optional[str] = Field(default=None, description="Lock key; set only for state-changing steps")
    blocked_reasons: List[str] = Field(default_factory=list)

    @property
    def ready(self) -> bool:
        return not self.blocked_reasons


class DiscoveryReport(BaseModel):
    """Discovery outcome for a whole plan."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    issue_id: str = Field(..., pattern=ISSUE_ID_PATTERN)
    tenant_id: str = Field(..., min_length=3, max_length=64)
    plan_hash: str = Field(..., pattern=r"^[a-f0-9]{64}$")
    steps: List[StepDiscovery] = Field(..., min_length=1)
    checked_at: datetime = Field(default_factory=datetime.utcnow)

    @property
    def ready_to_execute(self) -> bool:
        return all(step.ready for step in self.steps)

    @property
    def blocked_steps(self) -> List[StepDiscovery]:
        return [step for step in self.steps if not step.ready]

    @property
    def runnable_diagnostics(self) -> List[StepDiscovery]:
        """Read-only steps that can still run when other steps are blocked (INC-2043)."""
        return [step for step in self.steps if step.ready and step.read_only]

    @property
    def lock_keys(self) -> List[str]:
        return sorted({step.resource_key for step in self.steps if step.resource_key})

    @property
    def target_environment(self) -> Optional[EnvironmentEnum]:
        """Highest-risk environment among resolved targets; drives the policy's production +1."""
        envs = [step.target_environment for step in self.steps if step.target_environment]
        return max(envs, key=lambda env: ENVIRONMENT_RANK[env]) if envs else None


class ResourceLease(BaseModel):
    """A time-limited lock on one resource, with a fencing token that only ever increases."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    lease_id: str = Field(..., pattern=r"^LSE-[a-f0-9]{12}$")
    resource_key: str = Field(..., min_length=3, max_length=512)
    owner: str = Field(..., min_length=3, max_length=128, description="Run that holds the lock")
    fencing_token: int = Field(..., ge=1)
    acquired_at: datetime
    expires_at: datetime
