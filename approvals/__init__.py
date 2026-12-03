"""Approvals Management Subsystem (Module A8).

Provides:
- ApprovalManager: Tracks requests and enforces separation of duties (Edge Case 29).
- Dual approver enforcement for Level 4 critical mutations.
- ApprovalExpirationReaper: Sweeps requests and expires stale authorizations (Edge Case 30).
"""

from approvals.engine import (
    ApprovalManager,
    ApprovalError,
    SelfApprovalForbiddenError,
    ApprovalExpiredError,
    ApprovalNotFoundError,
    RoleLimitExceededError,
    InsufficientClearanceError,
    ROLE_MAX_APPROVAL_RISK,
    validate_approver_role_limits,
    validate_approver_clearance,
)
from approvals.expiration import (
    ApprovalExpirationReaper,
    is_request_expired,
)
from approvals.invalidation import (
    ApprovalEscalator,
    invalidate_on_change,
    invalidate_requests_for_plan,
)

__all__ = [
    "ApprovalManager",
    "ApprovalError",
    "SelfApprovalForbiddenError",
    "ApprovalExpiredError",
    "ApprovalNotFoundError",
    "RoleLimitExceededError",
    "InsufficientClearanceError",
    "ROLE_MAX_APPROVAL_RISK",
    "validate_approver_role_limits",
    "validate_approver_clearance",
    "ApprovalExpirationReaper",
    "is_request_expired",
    "ApprovalEscalator",
    "invalidate_on_change",
    "invalidate_requests_for_plan",
]
