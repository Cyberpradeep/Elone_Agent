"""Autonomy Scorecard & Qualification Tracking Engine (Module A9).

Enforces:
- 10-Run Qualification Gate: Requires 10 consecutive successful runs in Supervised
  mode before an SOP qualifies for Policy-Based autonomous execution.
- Automatic Demotion Trigger: Any single execution failure, verification failure,
  step timeout, or rollback resets consecutive successes to 0 and immediately
  demotes the SOP back to Supervised mode.
- Thread-safe tracking with double-checked locking.
"""

from datetime import datetime
import threading
from typing import Dict, List, Optional, Tuple, Union
from pydantic import BaseModel, ConfigDict, Field
from approvals.engine import validate_approver_role_limits
from contracts.policy import EnvironmentEnum
from orchestrator.state_graph import ExecutionModeEnum


QUALIFICATION_THRESHOLD = 10


class PromotionDeniedError(ValueError):
    """Raised when an SOP cannot be promoted to POLICY_BASED autonomy."""
    pass


def _normalize_env(environment: Union[EnvironmentEnum, str]) -> str:
    return environment.value if isinstance(environment, EnvironmentEnum) else str(environment).strip().upper()


class AutonomyScorecardRecord(BaseModel):
    """Immutable status snapshot for an SOP's autonomy qualification per environment."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sop_id: str
    environment: str = "DEV"
    consecutive_successes: int = Field(default=0, ge=0)
    total_runs: int = Field(default=0, ge=0)
    successful_runs: int = Field(default=0, ge=0)
    failed_runs: int = Field(default=0, ge=0)
    is_qualified: bool = False
    is_promoted: bool = False
    promotion_approvers: List[str] = Field(default_factory=list)
    active_mode: ExecutionModeEnum = ExecutionModeEnum.SUPERVISED
    last_demoted_at: Optional[datetime] = None
    last_demoted_reason: Optional[str] = None
    last_updated: datetime = Field(default_factory=datetime.utcnow)


class AutonomyScorecard:
    """Thread-safe persistent tracker for SOP autonomy qualification, promotion, and demotion."""

    def __init__(self, qualification_threshold: int = QUALIFICATION_THRESHOLD):
        self.qualification_threshold = qualification_threshold
        self._records: Dict[Tuple[str, str], AutonomyScorecardRecord] = {}
        self._lock = threading.Lock()

    def get_scorecard(
        self,
        sop_id: str,
        environment: Union[EnvironmentEnum, str] = EnvironmentEnum.DEV,
    ) -> AutonomyScorecardRecord:
        """Fetch current scorecard record for (sop_id, environment), initializing if absent."""
        env = _normalize_env(environment)
        key = (sop_id, env)
        with self._lock:
            if key not in self._records:
                self._records[key] = AutonomyScorecardRecord(
                    sop_id=sop_id,
                    environment=env,
                    last_updated=datetime.utcnow(),
                )
            return self._records[key]

    def list_scorecards(self) -> List[AutonomyScorecardRecord]:
        """List all tracked (SOP, environment) scorecards."""
        with self._lock:
            return sorted(self._records.values(), key=lambda r: (r.sop_id, r.environment))

    def is_qualified_for_policy_mode(
        self,
        sop_id: str,
        environment: Union[EnvironmentEnum, str] = EnvironmentEnum.DEV,
    ) -> bool:
        """Return True if the SOP has reached consecutive run eligibility in that environment."""
        record = self.get_scorecard(sop_id, environment=environment)
        return record.is_qualified

    def record_run(
        self,
        sop_id: str,
        success: bool,
        mode: ExecutionModeEnum = ExecutionModeEnum.SUPERVISED,
        reason: Optional[str] = None,
        environment: Union[EnvironmentEnum, str] = EnvironmentEnum.DEV,
    ) -> AutonomyScorecardRecord:
        """Record the outcome of an execution run, updating consecutive successes or triggering demotion."""
        env = _normalize_env(environment)
        key = (sop_id, env)
        with self._lock:
            curr = self._records.get(
                key,
                AutonomyScorecardRecord(sop_id=sop_id, environment=env, last_updated=datetime.utcnow()),
            )

            now = datetime.utcnow()
            total = curr.total_runs + 1

            if success:
                successes = curr.successful_runs + 1
                failed = curr.failed_runs
                # Shadow runs don't count toward real operational qualification
                if mode in (ExecutionModeEnum.SUPERVISED, ExecutionModeEnum.POLICY_BASED):
                    consecutive = curr.consecutive_successes + 1
                else:
                    consecutive = curr.consecutive_successes

                qualified = consecutive >= self.qualification_threshold
                promoted = curr.is_promoted
                approvers = list(curr.promotion_approvers)
                active_mode = curr.active_mode
                demoted_at = curr.last_demoted_at
                demoted_reason = curr.last_demoted_reason
            else:
                # Failure trigger: Immediate automatic demotion
                successes = curr.successful_runs
                failed = curr.failed_runs + 1
                consecutive = 0
                qualified = False
                promoted = False
                approvers = []
                active_mode = ExecutionModeEnum.SUPERVISED
                demoted_at = now
                demoted_reason = reason or "Execution or verification failure"

            updated = AutonomyScorecardRecord(
                sop_id=sop_id,
                environment=env,
                consecutive_successes=consecutive,
                total_runs=total,
                successful_runs=successes,
                failed_runs=failed,
                is_qualified=qualified,
                is_promoted=promoted,
                promotion_approvers=approvers,
                active_mode=active_mode,
                last_demoted_at=demoted_at,
                last_demoted_reason=demoted_reason,
                last_updated=now,
            )
            self._records[key] = updated
            return updated

    def promote_to_policy_mode(
        self,
        sop_id: str,
        approver_1: str,
        approver_2: str,
        environment: Union[EnvironmentEnum, str] = EnvironmentEnum.DEV,
        approver_1_roles: Optional[List[str]] = None,
        approver_2_roles: Optional[List[str]] = None,
    ) -> AutonomyScorecardRecord:
        """Promote an eligible SOP in a specific environment using two distinct authorized approvers."""
        if not approver_1 or not approver_2 or approver_1 == approver_2:
            raise PromotionDeniedError("PROMOTION_REQUIRES_TWO_APPROVERS: Two distinct approver IDs are required.")
        if approver_1_roles is not None:
            validate_approver_role_limits(approver_1_roles, 4)
        if approver_2_roles is not None:
            validate_approver_role_limits(approver_2_roles, 4)

        env = _normalize_env(environment)
        key = (sop_id, env)
        with self._lock:
            curr = self._records.get(key)
            if not curr or not curr.is_qualified:
                curr_cnt = curr.consecutive_successes if curr else 0
                raise PromotionDeniedError(
                    f"NOT_ELIGIBLE_FOR_PROMOTION: SOP '{sop_id}' in '{env}' has "
                    f"{curr_cnt}/{self.qualification_threshold} consecutive successes."
                )

            updated = AutonomyScorecardRecord(
                sop_id=sop_id,
                environment=env,
                consecutive_successes=curr.consecutive_successes,
                total_runs=curr.total_runs,
                successful_runs=curr.successful_runs,
                failed_runs=curr.failed_runs,
                is_qualified=True,
                is_promoted=True,
                promotion_approvers=[approver_1, approver_2],
                active_mode=ExecutionModeEnum.POLICY_BASED,
                last_demoted_at=curr.last_demoted_at,
                last_demoted_reason=curr.last_demoted_reason,
                last_updated=datetime.utcnow(),
            )
            self._records[key] = updated
            return updated

    def demote(
        self,
        sop_id: str,
        reason: str = "Manual operator demotion",
        environment: Union[EnvironmentEnum, str] = EnvironmentEnum.DEV,
    ) -> AutonomyScorecardRecord:
        """Explicitly demote an SOP, resetting consecutive successes, eligibility, and promotion."""
        env = _normalize_env(environment)
        key = (sop_id, env)
        with self._lock:
            curr = self._records.get(
                key,
                AutonomyScorecardRecord(sop_id=sop_id, environment=env, last_updated=datetime.utcnow()),
            )
            now = datetime.utcnow()
            updated = AutonomyScorecardRecord(
                sop_id=sop_id,
                environment=env,
                consecutive_successes=0,
                total_runs=curr.total_runs,
                successful_runs=curr.successful_runs,
                failed_runs=curr.failed_runs,
                is_qualified=False,
                is_promoted=False,
                promotion_approvers=[],
                active_mode=ExecutionModeEnum.SUPERVISED,
                last_demoted_at=now,
                last_demoted_reason=reason,
                last_updated=now,
            )
            self._records[key] = updated
            return updated

    def reset(
        self,
        sop_id: str,
        environment: Union[EnvironmentEnum, str] = EnvironmentEnum.DEV,
    ) -> None:
        """Reset all scorecard metrics for an (SOP, environment)."""
        key = (sop_id, _normalize_env(environment))
        with self._lock:
            if key in self._records:
                del self._records[key]
