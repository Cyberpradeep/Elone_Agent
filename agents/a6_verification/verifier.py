"""Step Verifier (A6).

For each executed step, decides whether verification is needed and, if so,
runs an independent check: wait the settle time, then observe the target
across the observation window. The result is a VerificationResult backed by
POST_STATE evidence. No LLM is involved in this decision.

- Steps that did not complete are not verified (their status already says why).
- Read-only steps are not verified: their own result is the evidence.
- Notification steps (ServiceNow notes, PagerDuty pages) need no check.
- A state-changing step with no usable check is INCONCLUSIVE, never PASSED.
"""

import logging
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from contracts.audit import AuditEventTypeEnum
from contracts.execution import Evidence, EvidenceKindEnum, StepExecutionResult, StepStatusEnum
from contracts.plan import ExecutionPlan, ExecutionStep
from contracts.verification import (
    StepVerification,
    VerificationMethodEnum,
    VerificationResult,
    VerificationStatusEnum,
    _mismatches,
)
from agents.a5_execution.audit_sink import AuditSink
from agents.a5_execution.executor import invoke_with_credential
from agents.a6_verification.checks import DEFAULT_CHECKS, NO_VERIFICATION_NEEDED, VerificationCheck
from tools.credentials.broker import CredentialBroker
from tools.registry.registry import ToolRegistry

logger = logging.getLogger(__name__)

ACTOR = "a6_verifier"


class StepVerifier:
    def __init__(
        self,
        registry: ToolRegistry,
        audit: AuditSink,
        broker: Optional[CredentialBroker] = None,
        checks: Optional[Dict[Tuple[str, str], List[VerificationCheck]]] = None,
        no_verification: Optional[Dict[Tuple[str, str], str]] = None,
        sleep: Callable[[float], None] = time.sleep,
        call_timeout_seconds: Optional[float] = None,
    ):
        self.registry = registry
        self.audit = audit
        self.broker = broker
        self.checks = DEFAULT_CHECKS if checks is None else checks
        self.no_verification = NO_VERIFICATION_NEEDED if no_verification is None else no_verification
        self._sleep = sleep
        self.call_timeout_seconds = call_timeout_seconds

    # --- helpers ---

    def _audit(self, result: StepExecutionResult, event_type: AuditEventTypeEnum, payload: Dict[str, Any],
               *, is_rollback: bool = False) -> bool:
        try:
            event_payload = {"step_number": result.step_number, **payload}
            if is_rollback:
                event_payload["is_rollback"] = True
            self.audit.record(event_type, result.issue_id, result.tenant_id, ACTOR,
                              event_payload)
            return True
        except Exception:
            logger.exception("Audit write failed while verifying %s step %s", result.issue_id, result.step_number)
            return False

    def _is_read_only(self, step: ExecutionStep) -> bool:
        try:
            op = self.registry.get_spec(step.tool_name).get_operation(step.operation)
        except ValueError:
            return False
        return bool(op and op.read_only)

    def _not_required(self, step: ExecutionStep, reason: str) -> StepVerification:
        return StepVerification(step_number=step.step_number, required=False, reason=reason)

    # --- public ---

    def verify(self, plan: ExecutionPlan, step: ExecutionStep, result: StepExecutionResult,
               *, is_rollback: bool = False) -> StepVerification:
        if result.status == StepStatusEnum.SKIPPED_CONDITION:
            return self._not_required(step, "Step skipped by execute_if precondition; no change to verify")
        if not result.succeeded:
            return self._not_required(step, f"Step ended {result.status.value}; there is no change to verify")
        if not is_rollback and self._is_read_only(step):
            return self._not_required(step, "Read-only step; its own result is the evidence")
        reason = self.no_verification.get((step.tool_name, step.operation))
        if reason and not is_rollback:
            return self._not_required(step, reason)

        for check in self.checks.get((step.tool_name, step.operation), []):
            params = check.params(step, result, plan)
            if params is not None:
                return self._run_check(step, result, check, params, is_rollback=is_rollback)

        verification = self._result(
            result, VerificationStatusEnum.INCONCLUSIVE, VerificationMethodEnum.INDEPENDENT_READ, {}, {}, [],
            f"No independent check is available for {step.tool_name}.{step.operation}", None,
        )
        return self._finish(step, result, verification, [], is_rollback=is_rollback)

    def _run_check(self, step: ExecutionStep, result: StepExecutionResult, check: VerificationCheck,
                   params: Dict[str, Any], *, is_rollback: bool = False) -> StepVerification:
        evidence: List[Evidence] = []
        observed: Dict[str, Any] = {}
        status: Optional[VerificationStatusEnum] = None
        summary = ""

        self._sleep(check.settle_seconds)
        for index in range(check.observations):
            if index > 0:
                self._sleep(check.poll_interval_seconds)
            if not self._audit(result, AuditEventTypeEnum.TOOL_INVOKED, {
                "phase": "verification_read", "tool": check.read_tool, "operation": check.read_operation,
                "observation": index + 1,
            }, is_rollback=is_rollback):
                status, summary = VerificationStatusEnum.INCONCLUSIVE, "Audit store unavailable; read not performed"
                break

            read = invoke_with_credential(self.registry, self.broker, check.read_tool, check.read_operation, params,
                                          result.issue_id, step.step_number, self.call_timeout_seconds)
            evidence.append(Evidence.create(
                issue_id=result.issue_id,
                tenant_id=result.tenant_id,
                step_number=step.step_number,
                kind=EvidenceKindEnum.POST_STATE,
                content={
                    "check": check.description,
                    "tool": check.read_tool,
                    "operation": check.read_operation,
                    "observation": index + 1,
                    "outcome": read.outcome.value,
                    "output": read.output,
                    "error_code": read.error_code,
                },
            ))
            if not read.succeeded:
                status = VerificationStatusEnum.INCONCLUSIVE
                summary = f"Verification read {check.read_tool}.{check.read_operation} failed: {read.error_code}"
                break

            observed = check.observe(read.output or {})
            mismatched = bool(_mismatches(check.expected, observed))
            if check.mode == "stable" and mismatched:
                status = VerificationStatusEnum.FAILED
                summary = f"Check '{check.description}' failed on observation {index + 1}: observed {observed}"
                break
            if check.mode == "eventually" and not mismatched:
                status = VerificationStatusEnum.PASSED
                summary = f"Check '{check.description}' passed on observation {index + 1}"
                break

        if status is None:
            if check.mode == "stable":
                status = VerificationStatusEnum.PASSED
                summary = f"Check '{check.description}' held for all {check.observations} observations"
            else:
                status = VerificationStatusEnum.FAILED
                summary = f"Check '{check.description}' not reached within {check.observation_window_seconds:.0f}s"

        # A failed read gives nothing to compare; report expectations without claiming a mismatch
        expected = check.expected if status != VerificationStatusEnum.INCONCLUSIVE else {}
        verification = self._result(result, status, check.method, expected, observed,
                                    [e.evidence_id for e in evidence], summary, check)
        return self._finish(step, result, verification, evidence, is_rollback=is_rollback)

    def _result(self, result: StepExecutionResult, status: VerificationStatusEnum, method: VerificationMethodEnum,
                expected: Dict[str, Any], observed: Dict[str, Any], evidence_ids: List[str], summary: str,
                check: Optional[VerificationCheck]) -> VerificationResult:
        last_invocation = result.invocations[-1].invocation_id if result.invocations else None
        return VerificationResult(
            issue_id=result.issue_id,
            tenant_id=result.tenant_id,
            step_number=result.step_number,
            invocation_id=last_invocation,
            status=status,
            method=method,
            expected_state=expected,
            observed_state=observed,
            settle_seconds=check.settle_seconds if check else 0.0,
            observation_window_seconds=check.observation_window_seconds if check else 0.0,
            evidence_ids=evidence_ids,
            summary=summary[:2000],
        )

    def _finish(self, step: ExecutionStep, result: StepExecutionResult, verification: VerificationResult,
                evidence: List[Evidence], *, is_rollback: bool = False) -> StepVerification:
        if not self._audit(result, AuditEventTypeEnum.STEP_VERIFIED,
                           {"verification": verification.model_dump(mode="json")}, is_rollback=is_rollback):
            logger.critical("STEP_VERIFIED for %s step %s could not be audited", result.issue_id, step.step_number)
            if is_rollback:
                verification = verification.model_copy(update={
                    "status": VerificationStatusEnum.INCONCLUSIVE,
                    "expected_state": {},
                    "summary": "Rollback verification could not be audited; verification is inconclusive.",
                })
        return StepVerification(
            step_number=step.step_number,
            required=True,
            reason=f"{step.tool_name}.{step.operation} changes state and must be verified independently",
            result=verification,
            evidence=evidence,
        )
