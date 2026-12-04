"""Bridge Track B execution and verification workers into the Track A orchestrator.

The bridge adapts the real A5/A6 contracts to the small executor/verifier interfaces
used by orchestrator.state_graph without changing the orchestrator implementation.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from concurrent.futures import Future, TimeoutError
from typing import Any, Dict, Optional

from agents.a3_discovery import InMemoryLockManager, ToolDiscovery
from agents.a5_execution import ExecutorWorker, StepContext, StepExecutor
from agents.a6_verification import StepVerifier
from contracts.audit import AuditEventTypeEnum
from contracts.discovery import StepDiscovery
from contracts.execution import StepExecutionResult, StepStatusEnum
from contracts.plan import ExecutionStep, ExecutionPlan

logger = logging.getLogger(__name__)

__all__ = ["RealExecutorBridge", "RealVerifierBridge"]


class RealExecutorBridge:
    """Adapt real A5/A6 workers to the orchestrator's executor/verifier API."""

    def __init__(
        self,
        executor: Optional[ExecutorWorker | StepExecutor] = None,
        verifier: Optional[StepVerifier] = None,
        audit: Optional[Any] = None,
        *,
        timeout_seconds: Optional[float] = None,
        per_step_timeout_seconds: Optional[float] = None,
        step_executor: Optional[StepExecutor] = None,
        executor_worker: Optional[ExecutorWorker] = None,
        step_verifier: Optional[StepVerifier] = None,
        audit_sink: Optional[Any] = None,
        cmdb: Optional[Any] = None,
    ) -> None:
        executor = executor or step_executor or executor_worker
        verifier = verifier or step_verifier
        audit = audit or audit_sink

        if isinstance(executor, ExecutorWorker):
            self.worker = executor
            self.executor = executor.executor
        elif isinstance(executor, StepExecutor):
            self.executor = executor
            self.worker = ExecutorWorker(executor)
        elif executor is not None:
            raise TypeError("executor must be a StepExecutor or ExecutorWorker")
        else:
            self.executor = None
            self.worker = None

        self.verifier = verifier
        self.audit = audit or getattr(self.executor, "audit", None)
        if self.audit is None:
            raise ValueError("an audit store is required")

        if timeout_seconds is not None:
            per_step_timeout_seconds = timeout_seconds
        self.timeout_seconds = float(per_step_timeout_seconds or 30.0)
        self.locks = getattr(self.executor, "locks", InMemoryLockManager())
        self.cmdb = cmdb
        self._lock = threading.RLock()
        self._bound_runs: Dict[str, Dict[str, Any]] = {}
        self._results: Dict[tuple[str, str, str, int], StepExecutionResult] = {}
        self._steps: Dict[tuple[str, str, str, int], ExecutionStep] = {}
        self._plans: Dict[str, ExecutionPlan] = {}
        self._acquired_leases: Dict[str, list[Any]] = {}

    def set_run_context(
        self,
        run_id: str,
        issue_id: str,
        tenant_id: str,
        plan_hash: Optional[str] = None,
        plan: Optional[ExecutionPlan] = None,
    ) -> None:
        """Bind a run's complete identity and optional plan for thread-safe reuse."""
        if not run_id or not issue_id or not tenant_id:
            raise ValueError("run_id, issue_id, and tenant_id are required")
        effective_plan_hash = str(plan_hash) if plan_hash else (plan.plan_hash if plan is not None else None)
        if not effective_plan_hash:
            raise ValueError("plan_hash or plan with plan_hash is required")
        bound = {
            "run_id": str(run_id),
            "issue_id": str(issue_id),
            "tenant_id": str(tenant_id),
            "plan_hash": effective_plan_hash,
        }
        with self._lock:
            self._bound_runs[str(run_id)] = bound
            if plan is not None:
                self._plans[str(run_id)] = plan

    def _audit(self, issue_id: str, tenant_id: str, run_id: str, step_number: int,
               event_type: AuditEventTypeEnum, payload: Dict[str, Any]) -> bool:
        try:
            self.audit.record(event_type, issue_id, tenant_id, "track_b_bridge", {
                "run_id": run_id,
                "step_number": step_number,
                "trace_id": payload.pop("trace_id", None),
                **payload,
            })
            return True
        except Exception:
            logger.exception("Audit store failed for run %s step %s", run_id, step_number)
            return False

    def _run_id(self, context: Optional[Any]) -> str:
        """Return only an explicitly supplied run id, never a default."""
        if isinstance(context, dict) and context.get("run_id"):
            return str(context["run_id"])
        if isinstance(context, StepContext) and context.run_id:
            return str(context.run_id)
        return ""

    def _resolve_context(self, context: Optional[Any], step: ExecutionStep) -> tuple[Optional[StepContext], Optional[str]]:
        """Resolve identity and discovery only from explicit context or set_run_context."""
        if isinstance(context, StepContext):
            if context.step != step:
                return None, "MISSING_RUN_CONTEXT"
            run_id, issue_id, tenant_id = context.run_id, context.issue_id, context.tenant_id
            plan_hash, discovery, lease = context.plan_hash, context.discovery, context.lease
        elif isinstance(context, dict):
            run_id = context.get("run_id")
            issue_id = context.get("issue_id")
            tenant_id = context.get("tenant_id")
            plan_hash = context.get("plan_hash")
            discovery = context.get("discovery")
            lease = context.get("lease")
        elif context is None:
            run_id = issue_id = tenant_id = plan_hash = None
            discovery = lease = None
        else:
            return None, "MISSING_RUN_CONTEXT"

        if run_id:
            with self._lock:
                bound = self._bound_runs.get(str(run_id))
                plan = self._plans.get(str(run_id))
            if bound is None:
                return None, "MISSING_RUN_CONTEXT"
            run_id = str(run_id)
            issue_id = issue_id or bound.get("issue_id")
            tenant_id = tenant_id or bound.get("tenant_id")
            plan_hash = plan_hash or bound.get("plan_hash")
        else:
            with self._lock:
                if len(self._bound_runs) == 1:
                    run_id = next(iter(self._bound_runs))
                    bound = self._bound_runs[run_id]
                    plan = self._plans.get(run_id)
                else:
                    return None, "MISSING_RUN_CONTEXT"
            issue_id = issue_id or bound.get("issue_id")
            tenant_id = tenant_id or bound.get("tenant_id")
            plan_hash = plan_hash or bound.get("plan_hash")

        if not run_id or not issue_id or not tenant_id or not plan_hash:
            return None, "MISSING_RUN_CONTEXT"

        if discovery is None:
            if plan is None or self.executor is None or self.cmdb is None:
                return None, "DISCOVERY_REQUIRED"
            registry = getattr(self.executor, "registry", None)
            if registry is None:
                return None, "DISCOVERY_REQUIRED"
            try:
                finder = ToolDiscovery(registry, self.cmdb, self.locks)
                report = finder.discover(plan, str(tenant_id))
                discovery = next((found for found in report.steps
                                  if found.step_number == step.step_number), None)
            except Exception:
                logger.exception("Discovery failed for run %s step %s", run_id, step.step_number)
                return None, "DISCOVERY_REQUIRED"
            if discovery is None:
                return None, "DISCOVERY_REQUIRED"

        if not isinstance(discovery, StepDiscovery):
            return None, "DISCOVERY_REQUIRED"

        if not discovery.read_only:
            if lease is None:
                if not discovery.resource_key:
                    return None, "LEASE_REQUIRED"
                try:
                    acquired = self.locks.acquire_all([discovery.resource_key], owner=str(run_id), ttl_seconds=30)
                    lease = acquired[0] if acquired else None
                    if lease is not None:
                        with self._lock:
                            self._acquired_leases.setdefault(str(run_id), []).append(lease)
                except Exception as exc:
                    logger.warning("Could not acquire lease for run %s: %s", run_id, exc)
                    lease = None
            if lease is None:
                return None, "LEASE_REQUIRED"

        return StepContext(issue_id=str(issue_id), tenant_id=str(tenant_id), plan_hash=str(plan_hash),
                           run_id=str(run_id), step=step, discovery=discovery, lease=lease), None

    def _context(self, step: ExecutionStep, context: Optional[Any]) -> StepContext:
        """Backward-compatible internal helper; strict resolution is performed by _resolve_context."""
        resolved, error = self._resolve_context(context, step)
        if error:
            raise ValueError(error)
        if resolved is None:
            raise ValueError("MISSING_RUN_CONTEXT")
        return resolved

    def execute_step(self, step: ExecutionStep, context: Optional[Dict[str, Any] | StepContext] = None) -> Dict[str, Any]:
        """Execute one step and never claim success without a confirmed real result and audit trail."""
        started = time.perf_counter()
        trace_id = str(uuid.uuid4())

        try:
            step = ExecutionStep.model_validate(step.model_dump(mode="python") if isinstance(step, ExecutionStep) else step)
        except Exception as exc:
            logger.warning("Rejected bad step input: %s", exc)
            return self._failed_result(
                0, "", "", "BAD_STEP_INPUT", "Invalid step input",
                trace_id, started, outcome_unknown=False,
            )

        resolved, error = self._resolve_context(context, step)
        if error:
            logger.warning("Rejected step %s because %s", step.step_number, error)
            return self._failed_result(step.step_number, step.tool_name, step.operation,
                                       error, error, trace_id, started, outcome_unknown=False)
        if resolved is None:
            return self._failed_result(step.step_number, step.tool_name, step.operation,
                                       "MISSING_RUN_CONTEXT", "MISSING_RUN_CONTEXT",
                                       trace_id, started, outcome_unknown=False)

        ctx = resolved
        run_id = ctx.run_id
        if not self._audit(ctx.issue_id, ctx.tenant_id, run_id, step.step_number,
                           AuditEventTypeEnum.STEP_STARTED,
                           {"trace_id": trace_id, "tool": step.tool_name, "operation": step.operation}):
            self.release_run(run_id)
            return self._failed_result(step.step_number, step.tool_name, step.operation,
                                       "AUDIT_UNAVAILABLE", "Audit store unavailable: no audit, no action",
                                       trace_id, started, outcome_unknown=False)

        real_result: Optional[StepExecutionResult] = None
        if self.worker is None:
            result_status = "BLOCKED"
            error_code = "EXECUTOR_UNAVAILABLE"
        else:
            try:
                future: Future = self.worker.submit(ctx)
                timeout = min(float(step.timeout_seconds), self.timeout_seconds)
                real_result = future.result(timeout=timeout)
                if not isinstance(real_result, StepExecutionResult):
                    raise RuntimeError("Executor returned an invalid result")
                result_status = real_result.status.value
                error_code = real_result.error_code or ""
            except TimeoutError:
                result_status = "OUTCOME_UNKNOWN"
                error_code = "STEP_TIMEOUT"
            except Exception as exc:
                logger.exception("Executor crashed for run %s step %s", run_id, step.step_number)
                result_status = "OUTCOME_UNKNOWN"
                error_code = "EXECUTOR_CRASH"

        outcome_unknown = real_result is None or real_result.status == StepStatusEnum.OUTCOME_UNKNOWN
        success = real_result is not None and real_result.succeeded

        if real_result is not None:
            evidence_ref = real_result.evidence[0].evidence_id if real_result.evidence else ""
            idempotency_key = real_result.idempotency_key
            stdout = real_result.output or {}
            stderr = real_result.message if not success else ""
        else:
            evidence_ref = ""
            idempotency_key = ""
            stdout = {}
            stderr = "Executor did not return a confirmed result"

        if not self._audit(ctx.issue_id, ctx.tenant_id, run_id, step.step_number,
                           AuditEventTypeEnum.STEP_FINISHED,
                           {"trace_id": trace_id, "status": result_status,
                            "error_code": error_code, "success": success,
                            "outcome_unknown": outcome_unknown}):
            success = False
            outcome_unknown = True
            result_status = "OUTCOME_UNKNOWN"
            error_code = "AUDIT_UNAVAILABLE"

        if success:
            key = (ctx.tenant_id, ctx.issue_id, run_id, step.step_number)
            with self._lock:
                self._results[key] = real_result
                self._steps[key] = step

        # Caller-provided leases are never owned by the bridge; bridge-acquired leases are released.
        # Bridge-acquired leases remain held until verify_step or release_run.

        return {
            "step_number": step.step_number,
            "tool_name": step.tool_name,
            "operation": step.operation,
            "exit_code": 0 if success else 1,
            "stdout": stdout,
            "stderr": stderr,
            "success": success,
            "status": result_status,
            "idempotency_key": idempotency_key,
            "evidence_ref": evidence_ref,
            "outcome_unknown": outcome_unknown,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "trace_id": trace_id,
        }

    def _release_acquired_for_step(self, run_id: str, resource_key: Optional[str]) -> None:
        """Release only bridge-owned leases associated with the completed step."""
        if not resource_key:
            return
        with self._lock:
            leases = list(self._acquired_leases.get(run_id, []))
        remaining = []
        for lease in leases:
            if lease.resource_key == resource_key:
                try:
                    self.locks.release(lease)
                except Exception:
                    logger.exception("Failed to release lease for run %s resource %s", run_id, resource_key)
            else:
                remaining.append(lease)
        with self._lock:
            if remaining:
                self._acquired_leases[run_id] = remaining
            else:
                self._acquired_leases.pop(run_id, None)

    def _failed_result(self, step_number: int, tool_name: str, operation: str, error: str,
                       message: str, trace_id: str, started: float,
                       outcome_unknown: bool) -> Dict[str, Any]:
        return {
            "step_number": step_number,
            "tool_name": tool_name,
            "operation": operation,
            "exit_code": 1,
            "stdout": {},
            "stderr": message,
            "success": False,
            "status": "OUTCOME_UNKNOWN" if outcome_unknown else "BLOCKED",
            "idempotency_key": "",
            "evidence_ref": "",
            "outcome_unknown": outcome_unknown,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "trace_id": trace_id,
        }

    def verify_step(self, step_number: int, expected: Optional[Dict[str, Any]] = None,
                    run_id: Optional[str] = None) -> Dict[str, Any]:
        """Verify a real result for an exact run, from the bound run or explicit run_id."""
        started = time.perf_counter()
        trace_id = str(uuid.uuid4())

        with self._lock:
            if run_id:
                selected_run_id = str(run_id)
            elif len(self._bound_runs) == 1:
                selected_run_id = next(iter(self._bound_runs))
            else:
                selected_run_id = ""

            if not selected_run_id:
                return self._verification_result(step_number, False, "MISSING_RUN_CONTEXT",
                                                 "A bound run or explicit run_id is required", {},
                                                 trace_id, started)

            bound = self._bound_runs.get(selected_run_id)
            if bound is None:
                return self._verification_result(step_number, False, "MISSING_RUN_CONTEXT",
                                                 "No run context is bound for this run", {},
                                                 trace_id, started)

            tenant_id = bound["tenant_id"]
            issue_id = bound["issue_id"]
            plan = self._plans.get(selected_run_id)
            key = (tenant_id, issue_id, selected_run_id, step_number)
            result = self._results.get(key)
            step = self._steps.get(key)

        if result is None or step is None:
            self._audit(issue_id, tenant_id, selected_run_id, step_number,
                        AuditEventTypeEnum.STEP_VERIFIED,
                        {"trace_id": trace_id, "passed": False, "status": "NO_REAL_RESULT"})
            return self._verification_result(step_number, False, "FAILED",
                                             "No real execution result exists for this run and step", {},
                                             trace_id, started)

        if not self._audit(result.issue_id, result.tenant_id, selected_run_id, step_number,
                           AuditEventTypeEnum.STEP_VERIFIED,
                           {"trace_id": trace_id, "phase": "before"}):
            return self._verification_result(step_number, False, "INCONCLUSIVE",
                                             "Audit store unavailable; verification was not performed", {},
                                             trace_id, started)

        if plan is None:
            real_status = "INCONCLUSIVE"
            evidence: Dict[str, Any] = {}
            message = "No bound execution plan exists for this run"
            passed = False
        elif self.verifier is None:
            real_status = "INCONCLUSIVE"
            evidence: Dict[str, Any] = {}
            message = "Verifier unavailable"
            passed = False
        else:
            try:
                effective_plan = plan
                verified = self.verifier.verify(effective_plan, step, result)
                real_status = verified.result.status.value if verified.result is not None else "NOT_REQUIRED"
                evidence_ids = list(verified.result.evidence_ids) if verified.result is not None else []
                evidence = {"status": real_status, "evidence_ids": evidence_ids}
                message = verified.result.summary if verified.result is not None else verified.reason
                passed = real_status == "PASSED" and bool(evidence_ids)

                if expected is not None:
                    observed = verified.result.observed_state if verified.result is not None else {}
                    mismatches = {key: observed.get(key) for key, value in expected.items()
                                  if observed.get(key) != value}
                    if mismatches:
                        passed = False
                        message = f"Expected verification state differs: {mismatches}"
            except Exception as exc:
                logger.exception("Verifier crashed for run %s step %s", selected_run_id, step_number)
                real_status = "INCONCLUSIVE"
                evidence = {}
                message = f"Verifier crashed: {type(exc).__name__}"
                passed = False

        if not self._audit(result.issue_id, result.tenant_id, selected_run_id, step_number,
                           AuditEventTypeEnum.STEP_VERIFIED,
                           {"trace_id": trace_id, "passed": passed, "status": real_status,
                            "evidence_ids": evidence.get("evidence_ids", [])}):
            passed = False
            real_status = "INCONCLUSIVE"
            evidence = {}
            message = "Audit store unavailable after verification; fail closed"

        self._release_acquired_leases_for_run(selected_run_id)

        return self._verification_result(step_number, passed, real_status, message, evidence,
                                         trace_id, started)

    @staticmethod
    def _verification_result(step_number: int, passed: bool, status: str, message: str,
                             evidence: Dict[str, Any], trace_id: str, started: float) -> Dict[str, Any]:
        return {
            "step_number": step_number,
            "passed": passed,
            "message": message,
            "evidence": evidence,
            "status": status,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "trace_id": trace_id,
        }

    def release_run(self, run_id: str) -> None:
        """Release leases and remove every piece of state owned by a run."""
        if not run_id:
            return
        selected = str(run_id)
        with self._lock:
            leases = list(self._acquired_leases.pop(selected, []))
            self._bound_runs.pop(selected, None)
            self._plans.pop(selected, None)
            for key in [key for key in self._results if key[2] == selected]:
                self._results.pop(key, None)
            for key in [key for key in self._steps if key[2] == selected]:
                self._steps.pop(key, None)
        for lease in leases:
            try:
                self.locks.release(lease)
            except Exception:
                logger.exception("Failed to release lease for run %s resource %s", run_id, lease.resource_key)

    def _release_acquired_leases_for_run(self, run_id: str) -> None:
        """Release every bridge-acquired lease for a run after verification completes."""
        with self._lock:
            leases = list(self._acquired_leases.pop(str(run_id), []))
        for lease in leases:
            try:
                self.locks.release(lease)
            except Exception:
                logger.exception("Failed to release lease for run %s resource %s", run_id, lease.resource_key)


class RealVerifierBridge:
    """Small verifier adapter backed by the same bridge instance as Track B execution."""

    def __init__(self, executor_bridge: RealExecutorBridge) -> None:
        if not isinstance(executor_bridge, RealExecutorBridge):
            raise TypeError("executor_bridge must be a RealExecutorBridge")
        self.bridge = executor_bridge

    def verify_step(self, step_number: int, expected: Optional[Dict[str, Any]] = None,
                    run_id: Optional[str] = None) -> Dict[str, Any]:
        return self.bridge.verify_step(step_number, expected, run_id=run_id)
