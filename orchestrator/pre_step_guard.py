"""Pre-Mutation Hub Status Re-Check Guard.

Mandated by Security Rule 5 (Page 7) & Edge Case 4:
Immediately before dispatching each state-changing step, the orchestrator queries
the Hub to verify that the active SOP is still PUBLISHED and its canonical SHA-256
hash matches the original plan binding.
"""

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

HUB_STATUS_UNAVAILABLE = "Hub status unavailable"


class PreStepGuardResult:
    """Outcome of pre-mutation Hub re-check. A failed check means STOPPED: nothing is sent."""

    def __init__(self, passed: bool, reason: str):
        self.passed = passed
        self.reason = reason
        self.stopped = not passed


def verify_pre_step_guard(
    sop_id: str,
    expected_canonical_hash: str,
    hub_service: Optional[Any] = None,
) -> PreStepGuardResult:
    """Authoritative pre-step guard check against Hub before any mutation step.

    Fails closed if:
    1. Hub is unreachable (ConnectionError / network failure) -> Rule 7
    2. SOP status is not 'PUBLISHED' (e.g. DEACTIVATED, SUPERSEDED, DRAFT) -> Rule 5
    3. The Hub canonical SHA-256 hash has changed since plan creation -> Edge Case 4
    """
    if hub_service is None:
        # No Hub configured: never substitute a mock. Fail closed.
        logger.error("Pre-step guard for %s has no Hub client; stopping", sop_id)
        return PreStepGuardResult(passed=False, reason=f"{HUB_STATUS_UNAVAILABLE}: no Hub client is configured")

    try:
        status_info = hub_service.get_sop_status(sop_id)
    except Exception as e:
        # Rule 7: Fail closed when Hub is unreachable (logged, reported, never ignored)
        logger.error("Pre-step guard Hub check failed for %s: %s", sop_id, type(e).__name__)
        return PreStepGuardResult(
            passed=False,
            reason=f"{HUB_STATUS_UNAVAILABLE}: Hub unreachable during pre-mutation check: {str(e)}",
        )
    if not isinstance(status_info, dict):
        return PreStepGuardResult(passed=False, reason=f"{HUB_STATUS_UNAVAILABLE}: Hub status reply is malformed")

    current_status = status_info.get("status")
    if current_status != "PUBLISHED":
        return PreStepGuardResult(
            passed=False,
            reason=f"SOP {sop_id} is in invalid state '{current_status}'. Only 'PUBLISHED' SOPs may mutate systems.",
        )

    current_hash = status_info.get("canonical_hash")
    if current_hash != expected_canonical_hash:
        return PreStepGuardResult(
            passed=False,
            reason=(
                f"SOP {sop_id} hash mismatch detected! Expected '{expected_canonical_hash}', "
                f"but Hub reported '{current_hash}'. SOP was modified after plan creation."
            ),
        )

    return PreStepGuardResult(passed=True, reason="SOP is PUBLISHED and hash is verified")

