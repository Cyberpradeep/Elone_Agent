"""Final Status Rules (A6).

Turns step results and verifications into one final status, using fixed
rules checked in this order:

1. Security block (no SOP, injection, signature failure)  -> BLOCKED
2. Any step stopped by kill switch or cancel               -> STOPPED
3. Any unknown outcome, or a change not verified as PASSED -> NEEDS_HUMAN_INTERVENTION
4. Any step FAILED (e.g. retries exhausted)                -> FAILED
5. Any step BLOCKED or not run                             -> NEEDS_HUMAN_INTERVENTION
6. Otherwise every step succeeded and is verified          -> SUCCESS

SUCCESS is only possible when every step succeeded (or was already done) and
every required verification PASSED. A tool reporting success is never enough
(edge case 24). Every outcome other than SUCCESS escalates.
"""

from typing import Dict, List, Optional

from contracts.execution import StepExecutionResult, StepStatusEnum
from contracts.plan import ExecutionPlan
from contracts.verification import (
    FinalStatusEnum,
    RunOutcome,
    StepVerification,
    VerificationStatusEnum,
)

NEXT_ACTIONS = {
    FinalStatusEnum.SUCCESS: "Review the report and close the incident.",
    FinalStatusEnum.FAILED: "Escalate to the owning team with the evidence; the engine stopped safely after retries.",
    FinalStatusEnum.NEEDS_HUMAN_INTERVENTION: "On-call engineer to review the evidence and finish the remaining work.",
    FinalStatusEnum.BLOCKED: "No action was taken. Review the request with the security team.",
    FinalStatusEnum.STOPPED: "An operator stopped the run. Review completed steps before restarting.",
}


def decide_final_status(
    issue_id: str,
    tenant_id: str,
    plan: Optional[ExecutionPlan],
    step_results: List[StepExecutionResult],
    verifications: List[StepVerification],
    blocked_reason: Optional[str] = None,
) -> RunOutcome:
    results: Dict[int, StepExecutionResult] = {r.step_number: r for r in step_results}
    checks: Dict[int, StepVerification] = {v.step_number: v for v in verifications}
    evidence_ids = [e.evidence_id for r in step_results for e in r.evidence]
    evidence_ids += [e.evidence_id for v in verifications for e in v.evidence]

    def outcome(status: FinalStatusEnum, reasons: List[str], total: int, succeeded: int, verified: int) -> RunOutcome:
        detail = f" ({reasons[0]})" if reasons and status != FinalStatusEnum.SUCCESS else ""
        return RunOutcome(
            issue_id=issue_id,
            tenant_id=tenant_id,
            plan_hash=plan.plan_hash if plan else None,
            final_status=status,
            reasons=reasons,
            next_action=(NEXT_ACTIONS[status] + detail)[:500],
            escalate=status != FinalStatusEnum.SUCCESS,
            steps_total=total,
            steps_succeeded=succeeded,
            steps_verified=verified,
            evidence_ids=evidence_ids,
        )

    # Rule 1
    if blocked_reason:
        return outcome(FinalStatusEnum.BLOCKED, [blocked_reason], len(plan.steps) if plan else 0, 0, 0)
    if plan is None:
        return outcome(FinalStatusEnum.BLOCKED, ["NO_PLAN"], 0, 0, 0)

    stopped, unknown, failed, blocked = [], [], [], []
    succeeded = verified = 0
    for step in plan.steps:
        n = step.step_number
        result = results.get(n)
        if result is None:
            blocked.append(f"STEP_{n}_NOT_RUN")
            continue
        if result.status == StepStatusEnum.STOPPED:
            stopped.append(f"STEP_{n}_STOPPED:{result.error_code}")
        elif result.status == StepStatusEnum.OUTCOME_UNKNOWN:
            unknown.append(f"STEP_{n}_OUTCOME_UNKNOWN:{result.error_code}")
        elif result.status == StepStatusEnum.FAILED:
            failed.append(f"STEP_{n}_FAILED:{result.error_code}")
        elif result.status == StepStatusEnum.BLOCKED:
            blocked.append(f"STEP_{n}_BLOCKED:{result.error_code}")
        else:
            succeeded += 1
            check = checks.get(n)
            if check is None:
                unknown.append(f"STEP_{n}_NOT_VERIFIED")
            elif check.verified:
                verified += 1
            else:
                status = check.result.status if check.result else VerificationStatusEnum.INCONCLUSIVE
                unknown.append(f"STEP_{n}_VERIFICATION_{status.value}")

    total = len(plan.steps)
    if stopped:  # Rule 2
        return outcome(FinalStatusEnum.STOPPED, stopped + unknown + failed + blocked, total, succeeded, verified)
    if unknown:  # Rule 3
        return outcome(FinalStatusEnum.NEEDS_HUMAN_INTERVENTION, unknown + failed + blocked, total, succeeded, verified)
    if failed:  # Rule 4
        return outcome(FinalStatusEnum.FAILED, failed + blocked, total, succeeded, verified)
    if blocked:  # Rule 5
        return outcome(FinalStatusEnum.NEEDS_HUMAN_INTERVENTION, blocked, total, succeeded, verified)
    return outcome(FinalStatusEnum.SUCCESS, [], total, succeeded, verified)  # Rule 6
