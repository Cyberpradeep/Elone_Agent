"""Step Executor (A5).

Runs one approved plan step through the tool registry. No LLM is used here:
every decision is a fixed rule.

Order of work for each step
---------------------------
1. Audit STEP_STARTED. If the audit store is down, stop ("no audit, no action").
2. Pre-checks: kill switch, discovery result, change freeze (state-changing
   steps), and a live lease with a current fencing token on the resource.
3. Already-done check: if a state probe shows the target is already in the
   desired state, skip the step (edge case 8).
4. Attempts (1 + up to 3 retries, backoff with jitter). Each attempt is
   audited before the call, uses a fresh per-step credential, and is recorded
   as a ToolInvocation with Evidence. The same idempotency key is used on
   every attempt.
5. After a timeout or failure on a state-changing step, re-check state before
   retrying. If the change did happen, stop: it is done (INC-2041). If state
   cannot be checked and repeating is unsafe, return OUTCOME_UNKNOWN for a human.
"""

import logging
import random
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from contracts.audit import AuditEventTypeEnum
from contracts.discovery import ResourceLease, StepDiscovery
from contracts.execution import (
    Evidence,
    EvidenceKindEnum,
    InvocationOutcomeEnum,
    StepExecutionResult,
    StepStatusEnum,
    ToolInvocation,
    compute_idempotency_key,
    new_invocation_id,
)
from contracts.plan import HUMAN_HANDOVER_TOOL, MANUAL_STEP_TYPE, ExecutionStep
from contracts.tools import OperationSpec
from agents.a3_discovery.locks import ResourceLockManager, StaleLeaseError
from agents.a5_execution.audit_sink import AuditSink
from agents.a5_execution.freeze import ChangeFreezeCalendar
from agents.a5_execution.probes import DEFAULT_PROBES, StateProbe
from agents.a5_execution.retry import RetryPolicy
from tools.adapters.base import AdapterResult, build_result
from tools.credentials.broker import CredentialBroker, CredentialError
from tools.registry.registry import ToolRegistry

logger = logging.getLogger(__name__)

ACTOR = "a5_executor"
OUTCOMES_WITH_ERROR = {InvocationOutcomeEnum.FAILED, InvocationOutcomeEnum.TIMEOUT_UNKNOWN,
                       InvocationOutcomeEnum.REJECTED}


def invoke_with_credential(
    registry: ToolRegistry,
    broker: Optional[CredentialBroker],
    tool: str,
    operation: str,
    params: Dict[str, Any],
    issue_id: str,
    step_number: int,
    timeout_seconds: Optional[float] = None,
) -> AdapterResult:
    """Call the registry, with a fresh per-step credential (revoked afterwards) when the tool needs one."""
    if broker is not None and broker.has_binding(tool):
        try:
            with broker.step_credential(tool, operation, issue_id, step_number) as cred:
                return registry.invoke(tool, operation, params, timeout_seconds=timeout_seconds, credential=cred)
        except CredentialError as e:
            return build_result(tool, operation, InvocationOutcomeEnum.REJECTED, params, datetime.utcnow(),
                                error_code=e.code, error_message=e.message[:2000])
    return registry.invoke(tool, operation, params, timeout_seconds=timeout_seconds)


@dataclass(frozen=True)
class StepContext:
    """Everything the executor needs for one step of one approved plan."""

    issue_id: str
    tenant_id: str
    plan_hash: str
    run_id: str
    step: ExecutionStep
    discovery: StepDiscovery
    lease: Optional[ResourceLease] = None
    is_rollback: bool = False


class _Run:
    """Invocations and evidence collected while executing one step."""

    def __init__(self, ctx: StepContext):
        self.ctx = ctx
        self.key = compute_idempotency_key(ctx.issue_id, ctx.plan_hash, ctx.step.step_number)
        self.invocations: List[ToolInvocation] = []
        self.evidence: List[Evidence] = []
        self.started_perf: float = time.perf_counter()

    def any_unknown(self) -> bool:
        return any(i.outcome == InvocationOutcomeEnum.TIMEOUT_UNKNOWN for i in self.invocations)

    def any_side_effect(self) -> bool:
        return any(i.side_effect_possible for i in self.invocations)


class StepExecutor:
    """Executes plan steps with pre-checks, retries, state checks, audit and evidence."""

    def __init__(
        self,
        registry: ToolRegistry,
        locks: ResourceLockManager,
        audit: AuditSink,
        broker: Optional[CredentialBroker] = None,
        freeze: Optional[ChangeFreezeCalendar] = None,
        retry_policy: Optional[RetryPolicy] = None,
        probes: Optional[Dict[Tuple[str, str], StateProbe]] = None,
        kill_switch: Optional[Any] = None,
        sleep: Callable[[float], None] = time.sleep,
        rng: Callable[[], float] = random.random,
        clock: Callable[[], datetime] = datetime.utcnow,
        max_parallel_reads: int = 4,
        call_timeout_seconds: Optional[float] = None,
    ):
        """call_timeout_seconds overrides every ToolSpec timeout; for tests and failure drills only."""
        if kill_switch is None:
            from orchestrator.kill_switch import GLOBAL_KILL_SWITCH

            kill_switch = GLOBAL_KILL_SWITCH
        self.registry = registry
        self.locks = locks
        self.audit = audit
        self.broker = broker
        self.freeze = freeze or ChangeFreezeCalendar()
        self.policy = retry_policy or RetryPolicy()
        self.probes = DEFAULT_PROBES if probes is None else probes
        self.kill_switch = kill_switch
        self._sleep = sleep
        self._rng = rng
        self._clock = clock
        self.max_parallel_reads = max(1, max_parallel_reads)
        self.call_timeout_seconds = call_timeout_seconds

    # --- helpers ---

    def _stopped(self, ctx: StepContext) -> bool:
        return bool(self.kill_switch.is_thread_stopped(ctx.issue_id))

    def _audit(self, ctx: StepContext, event_type: AuditEventTypeEnum, payload: Dict[str, Any]) -> bool:
        try:
            event_payload = {"run_id": ctx.run_id, "step_number": ctx.step.step_number, **payload}
            if ctx.is_rollback:
                event_payload["is_rollback"] = True
            self.audit.record(event_type, ctx.issue_id, ctx.tenant_id, ACTOR,
                              event_payload)
            return True
        except Exception:
            logger.exception("Audit write failed for %s step %s", ctx.issue_id, ctx.step.step_number)
            return False

    def _op_spec(self, step: ExecutionStep) -> Optional[OperationSpec]:
        try:
            return self.registry.get_spec(step.tool_name).get_operation(step.operation)
        except ValueError:
            return None

    def _lease_problem(self, ctx: StepContext) -> Optional[str]:
        """Error code if the step's resource is not safely locked by this run, else None."""
        key = ctx.discovery.resource_key
        if not key:
            return None
        lease = ctx.lease
        if lease is None or lease.resource_key != key or lease.owner != ctx.run_id:
            return "LOCK_NOT_HELD"
        try:
            self.locks.validate(lease)
        except StaleLeaseError:
            return "STALE_LEASE"
        return None

    def _invoke(self, ctx: StepContext, tool: str, operation: str, params: Dict[str, Any]) -> AdapterResult:
        return invoke_with_credential(self.registry, self.broker, tool, operation, params, ctx.issue_id,
                                      ctx.step.step_number, self.call_timeout_seconds)

    def _record_attempt(self, run: _Run, result: AdapterResult, attempt: int) -> ToolInvocation:
        ctx = run.ctx
        invocation_id = new_invocation_id()
        if result.succeeded:
            kind, content = EvidenceKindEnum.TOOL_OUTPUT, {"output": result.output, "raw": result.raw}
        else:
            kind, content = EvidenceKindEnum.ERROR, {
                "outcome": result.outcome.value,
                "error_code": result.error_code,
                "error_message": result.error_message,
            }
        evidence = Evidence.create(
            issue_id=ctx.issue_id,
            tenant_id=ctx.tenant_id,
            step_number=ctx.step.step_number,
            kind=kind,
            content=content,
            invocation_id=invocation_id,
            truncated=result.truncated,
        )
        invocation = ToolInvocation(
            invocation_id=invocation_id,
            issue_id=ctx.issue_id,
            tenant_id=ctx.tenant_id,
            step_number=ctx.step.step_number,
            tool_name=result.tool_name,
            operation=result.operation,
            parameters=result.parameters,
            idempotency_key=run.key,
            attempt=attempt,
            started_at=result.started_at,
            finished_at=result.finished_at,
            outcome=result.outcome,
            output=result.output if result.succeeded else None,
            error_code=result.error_code if result.outcome in OUTCOMES_WITH_ERROR else None,
            error_message=result.error_message,
            evidence_ids=[evidence.evidence_id],
        )
        run.evidence.append(evidence)
        run.invocations.append(invocation)
        return invocation

    def _probe(self, run: _Run, probe: StateProbe, kind: EvidenceKindEnum) -> Tuple[Optional[bool], Optional[Dict]]:
        """(True, output) if desired state holds, (False, output) if not, (None, None) if unknown."""
        ctx = run.ctx
        try:
            params = probe.params(ctx.step.parameters)
        except KeyError:
            return None, None
        if not self._audit(ctx, AuditEventTypeEnum.TOOL_INVOKED,
                           {"phase": "state_check", "tool": probe.read_tool, "operation": probe.read_operation}):
            return None, None
        result = self._invoke(ctx, probe.read_tool, probe.read_operation, params)
        run.evidence.append(Evidence.create(
            issue_id=ctx.issue_id,
            tenant_id=ctx.tenant_id,
            step_number=ctx.step.step_number,
            kind=kind,
            content={
                "check": probe.description,
                "tool": probe.read_tool,
                "operation": probe.read_operation,
                "outcome": result.outcome.value,
                "output": result.output,
                "error_code": result.error_code,
            },
        ))
        if not result.succeeded:
            return None, None
        return bool(probe.is_desired(result.output)), result.output

    def _finish(self, run: _Run, status: StepStatusEnum, error_code: Optional[str] = None,
                message: str = "", output: Optional[Dict[str, Any]] = None) -> StepExecutionResult:
        ctx = run.ctx
        result = StepExecutionResult(
            issue_id=ctx.issue_id,
            tenant_id=ctx.tenant_id,
            step_number=ctx.step.step_number,
            tool_name=ctx.step.tool_name,
            operation=ctx.step.operation,
            status=status,
            idempotency_key=run.key,
            invocations=run.invocations,
            evidence=run.evidence,
            output=output,
            error_code=error_code,
            message=message[:2000],
        )
        duration_ms = max(0, int((time.perf_counter() - run.started_perf) * 1000))
        if not self._audit(ctx, AuditEventTypeEnum.STEP_FINISHED, {
            "tool": ctx.step.tool_name,
            "operation": ctx.step.operation,
            "title": ctx.step.title,
            "status": status.value,
            "error_code": error_code,
            "attempts": result.attempts,
            "retries": max(0, result.attempts - 1),
            "duration_ms": duration_ms,
            "message": message[:500],
            "evidence_ids": [e.evidence_id for e in run.evidence],
        }):
            logger.critical("STEP_FINISHED for %s step %s could not be audited", ctx.issue_id, ctx.step.step_number)
            if ctx.is_rollback:
                return result.model_copy(update={
                    "status": StepStatusEnum.OUTCOME_UNKNOWN,
                    "error_code": "AUDIT_UNAVAILABLE",
                    "message": "Rollback may have run, but its final result could not be audited.",
                })
        return result

    def _refusal_status(self, run: _Run) -> StepStatusEnum:
        """Status for a refusal after earlier attempts: never claim 'nothing happened' if something may have."""
        if run.any_unknown():
            return StepStatusEnum.OUTCOME_UNKNOWN
        if run.any_side_effect():
            return StepStatusEnum.FAILED
        return StepStatusEnum.BLOCKED

    # --- main entry points ---

    def execute_step(self, ctx: StepContext) -> StepExecutionResult:
        step, discovery = ctx.step, ctx.discovery
        run = _Run(ctx)
        blocked = StepStatusEnum.BLOCKED

        if (step.step_number, step.tool_name, step.operation) != (
            discovery.step_number, discovery.tool_name, discovery.operation
        ):
            return self._finish(run, blocked, "DISCOVERY_MISMATCH", "Discovery result belongs to a different step")

        # 1. No audit, no action
        if not self._audit(ctx, AuditEventTypeEnum.STEP_STARTED,
                           {"tool": step.tool_name, "operation": step.operation, "idempotency_key": run.key}):
            return self._finish(run, blocked, "AUDIT_UNAVAILABLE", "Audit store unavailable: no audit, no action")

        # 2. Pre-checks
        if self._stopped(ctx):
            return self._finish(run, StepStatusEnum.STOPPED, "KILL_SWITCH", "Kill switch engaged before the step")
        if step.step_type == MANUAL_STEP_TYPE or step.tool_name == HUMAN_HANDOVER_TOOL:
            # Approved as manual: call nothing, stop the run and hand over (final status NEEDS_HUMAN).
            return self._finish(
                run, blocked, "MANUAL_STEP_HANDOVER",
                f"NEEDS_HUMAN: step {step.step_number} '{step.title}' is a manual step. "
                "A person must do it; the run stops here for hand-over.",
            )
        if not discovery.ready:
            return self._finish(run, blocked, discovery.blocked_reasons[0],
                                f"Discovery blocked the step: {', '.join(discovery.blocked_reasons)}")
        read_only = discovery.read_only
        if not read_only:
            window = self.freeze.active_freeze(ctx.tenant_id, discovery.target_environment, self._clock())
            if window:
                return self._finish(run, blocked, "CHANGE_FREEZE", f"Change freeze '{window.name}': {window.reason}")
            problem = self._lease_problem(ctx)
            if problem:
                return self._finish(run, blocked, problem, "This run does not hold a current lock on the resource")

        # 3. Already done?
        probe = None if read_only else self.probes.get((step.tool_name, step.operation))
        if probe and probe.skip_if_already_desired:
            desired, state = self._probe(run, probe, EvidenceKindEnum.PRE_STATE)
            if desired:
                return self._finish(run, StepStatusEnum.SKIPPED_ALREADY_DONE,
                                    message=f"Skipped: target already in desired state ({probe.description})",
                                    output=state)

        op_spec = self._op_spec(step)
        safe_to_repeat = read_only or bool(op_spec and op_spec.idempotent)
        last: Optional[AdapterResult] = None

        # 4. Attempts
        for attempt in range(1, self.policy.max_attempts + 1):
            backoff_ms = 0
            retry_reason = last.error_code if last else None
            if attempt > 1:
                delay = self.policy.delay_before(attempt, self._rng)
                backoff_ms = max(0, int(round(delay * 1000)))
                self._sleep(delay)
                if self._stopped(ctx):
                    return self._finish(run, StepStatusEnum.STOPPED, "KILL_SWITCH",
                                        f"Kill switch engaged before attempt {attempt}")
                if not read_only:
                    problem = self._lease_problem(ctx)
                    if problem:
                        return self._finish(run, self._refusal_status(run), problem,
                                            f"Lost the resource lock before attempt {attempt}")

            intent_payload: Dict[str, Any] = {
                "phase": "intent", "attempt": attempt, "tool": step.tool_name,
                "operation": step.operation, "idempotency_key": run.key,
            }
            if attempt > 1:
                intent_payload["backoff_ms"] = backoff_ms
                if retry_reason:
                    intent_payload["retry_reason"] = retry_reason
            if not self._audit(ctx, AuditEventTypeEnum.TOOL_INVOKED, intent_payload):
                return self._finish(run, self._refusal_status(run), "AUDIT_UNAVAILABLE",
                                    f"Audit store unavailable before attempt {attempt}: no audit, no action")

            result = self._invoke(ctx, step.tool_name, step.operation, step.parameters)
            invocation = self._record_attempt(run, result, attempt)
            last = result

            if not self._audit(ctx, AuditEventTypeEnum.TOOL_INVOKED,
                               {"phase": "result", "invocation": invocation.model_dump(mode="json")}):
                return self._finish(run, StepStatusEnum.OUTCOME_UNKNOWN, "AUDIT_UNAVAILABLE",
                                    "The tool was called but its result could not be audited")

            if result.succeeded:
                return self._finish(run, StepStatusEnum.SUCCEEDED, output=result.output,
                                    message=f"Succeeded on attempt {attempt}")
            if result.outcome == InvocationOutcomeEnum.REJECTED:
                return self._finish(run, self._refusal_status(run), result.error_code,
                                    result.error_message or "Call was refused before reaching the tool")
            if not self.policy.is_retryable(result):
                return self._finish(run, StepStatusEnum.FAILED, result.error_code,
                                    f"Non-retryable error on attempt {attempt}: {result.error_message or ''}")

            # 5. State check before any retry of a change
            if not read_only and invocation.side_effect_possible:
                if probe:
                    desired, state = self._probe(run, probe, EvidenceKindEnum.POST_STATE)
                    if desired:
                        return self._finish(run, StepStatusEnum.SUCCEEDED, output=state,
                                            message=f"Attempt {attempt} returned {result.error_code}, but a state "
                                                    f"check confirmed the change took effect ({probe.description})")
                    if desired is None:
                        return self._finish(run, StepStatusEnum.OUTCOME_UNKNOWN, "OUTCOME_UNKNOWN",
                                            f"Attempt {attempt} returned {result.error_code} and the state check "
                                            "failed; a human must confirm the target state")
                elif result.outcome == InvocationOutcomeEnum.TIMEOUT_UNKNOWN and not safe_to_repeat:
                    return self._finish(run, StepStatusEnum.OUTCOME_UNKNOWN, "OUTCOME_UNKNOWN",
                                        f"Attempt {attempt} timed out; the operation is not safe to repeat "
                                        "without a state check")

        return self._finish(run, StepStatusEnum.FAILED, "RETRIES_EXHAUSTED",
                            f"All {self.policy.max_attempts} attempts failed; last error "
                            f"{last.error_code if last else 'none'}")

    def execute_parallel_reads(self, contexts: List[StepContext]) -> List[StepExecutionResult]:
        """Run read-only steps at the same time. Results come back in input order."""
        if not contexts:
            return []
        if any(not ctx.discovery.read_only for ctx in contexts):
            raise ValueError("Only read-only steps may run in parallel")
        workers = min(self.max_parallel_reads, len(contexts))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="a5-read") as pool:
            return list(pool.map(self.execute_step, contexts))
