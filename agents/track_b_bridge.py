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

from agents.a3_discovery import InMemoryLockManager, ToolDiscovery, synthetic_pilot_cmdb
from agents.a5_execution import ExecutorWorker, StepContext, StepExecutor
from agents.a6_verification import StepVerifier
from contracts.audit import AuditEventTypeEnum
from contracts.discovery import ResourceLease, StepDiscovery
from contracts.execution import StepExecutionResult, StepStatusEnum
from contracts.plan import ExecutionStep, ExecutionPlan
from contracts.sop import SOPReference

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
        default_issue_id: str = "INC-0001",
        default_tenant_id: str = "tenant-default",
        default_plan_hash: str = "0" * 64,
        default_run_id: str = "run-default",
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
        self._lock = threading.RLock()
        self._thread = threading.local()
        self._results: Dict[str, Dict[int, StepExecutionResult]] = {}
        self._plans: Dict[str, ExecutionPlan] = {}
        self._steps: Dict[str, Dict[int, ExecutionStep]] = {}
        self._defaults = {
            "issue_id": default_issue_id,
            "tenant_id": default_tenant_id,
            "plan_hash": default_plan_hash,
            "run_id": default_run_id,
        }

    def set_run_context(
        self,
        run_id: str,
        issue_id: str,
        tenant_id: str,
        plan_hash: Optional[str] = None,
        plan: Optional[ExecutionPlan] = None,
    ) -> None:
        """Bind a run to its identity; useful when callers cannot add context to a step call."""
        if not run_id:
            raise ValueError("run_id is required")
        self._thread.run_id = str(run_id)
        self._thread.issue_id = str(issue_id)
        self._thread.tenant_id = str(tenant_id)
        self._thread.plan_hash = plan_hash or "0" * 64
        if plan is not None:
            with self._lock:
                self._plans[run_id] = plan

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
        if isinstance(context, dict) and context.get("run_id"):
            return str(context["run_id"])
        if isinstance(context, StepContext) and context.run_id:
            return str(context.run_id)
        return str(getattr(self._thread, "run_id", self._defaults["run_id"]))

    def _context(self, step: ExecutionStep, context: Optional[Any]) -> StepContext:
        if isinstance(context, StepContext):
            ctx = context
            if ctx.step != step:
                raise ValueError("StepContext.step does not match the requested step")
            return ctx

        if context is not None and not isinstance(context, dict):
            raise ValueError("context must be a dictionary or StepContext")

        values = dict(context or {}) if isinstance(context, dict) else {}
        run_id = str(values.get("run_id") or getattr(self._thread, "run_id", self._defaults["run_id"]))
        issue_id = str(values.get("issue_id") or getattr(self._thread, "issue_id", self._defaults["issue_id"]))
        tenant_id = str(values.get("tenant_id") or getattr(self._thread, "tenant_id", self._defaults["tenant_id"]))
        plan_hash = str(values.get("plan_hash") or getattr(self._thread, "plan_hash", self._defaults["plan_hash"]))

        discovery = values.get("discovery")
        lease = values.get("lease")
        if discovery is None:
            with self._lock:
                plan = self._plans.get(run_id)
            if plan is not None:
                registry = getattr(self.executor, "registry", None)
                if registry is not None:
                    finder = ToolDiscovery(registry, synthetic_pilot_cmdb(tenant_id), self.locks)
                    report = finder.discover(plan, tenant_id)
                    discovery = next((found for found in report.steps
                                      if found.step_number == step.step_number), None)
                    if discovery is not None and discovery.resource_key and lease is None:
                        leases = self.locks.acquire_all([discovery.resource_key], owner=run_id, ttl_seconds=30)
                        lease = leases[0] if leases else None
        if discovery is None:
            discovery = self._discover(step)

        plan = values.get("plan")
        if isinstance(plan, ExecutionPlan):
            with self._lock:
                self._plans[run_id] = plan

        return StepContext(
            issue_id=issue_id,
            tenant_id=tenant_id,
            plan_hash=plan_hash,
            run_id=run_id,
            step=step,
            discovery=discovery,
            lease=lease,
        )

    def _discover(self, step: ExecutionStep) -> StepDiscovery:
        registry = getattr(self.executor, "registry", None)
        read_only = False
        if registry is not None:
            try:
                read_only = bool(registry.get_spec(step.tool_name).get_operation(step.operation).read_only)
            except Exception:
                read_only = False
        return StepDiscovery(
            step_number=step.step_number,
            tool_name=step.tool_name,
            operation=step.operation,
            read_only=read_only,
            tool_status="AVAILABLE",
            target_status="NOT_APPLICABLE",
            resource_key=None,
        )

    def execute_step(self, step: ExecutionStep, context: Optional[Dict[str, Any] | StepContext] = None) -> Dict[str, Any]:
        """Execute one step and return mock-compatible fields plus Track B metadata."""
        started = time.perf_counter()
        trace_id = str(uuid.uuid4())

        try:
            step = ExecutionStep.model_validate(step.model_dump(mode="python") if isinstance(step, ExecutionStep) else step)
        except Exception as exc:
            logger.warning("Rejected bad step input: %s", exc)
            run_id = self._run_id(context)
            issue_id = str((context or {}).get("issue_id", getattr(self._thread, "issue_id", self._defaults["issue_id"]))) if isinstance(context, dict) else getattr(self._thread, "issue_id", self._defaults["issue_id"])
            tenant_id = str((context or {}).get("tenant_id", getattr(self._thread, "tenant_id", self._defaults["tenant_id"]))) if isinstance(context, dict) else getattr(self._thread, "tenant_id", self._defaults["tenant_id"])
            self._audit(issue_id, tenant_id, run_id, 0, AuditEventTypeEnum.STEP_STARTED,
                        {"trace_id": trace_id, "status": "BAD_STEP_INPUT"})
            return self._failed_result(0, "", "", "BAD_STEP_INPUT", "Invalid step input", trace_id, started,
                                       outcome_unknown=False)

        run_id = self._run_id(context)
        self._thread.run_id = run_id
        try:
            ctx = self._context(step, context)
        except Exception as exc:
            logger.warning("Rejected bad execution context: %s", exc)
            self._audit(self._defaults["issue_id"], self._defaults["tenant_id"], run_id, step.step_number,
                        AuditEventTypeEnum.STEP_STARTED, {"trace_id": trace_id, "status": "BAD_STEP_INPUT"})
            return self._failed_result(step.step_number, step.tool_name, step.operation,
                                       "BAD_CONTEXT", "Invalid execution context", trace_id, started,
                                       outcome_unknown=False)

        if not self._audit(ctx.issue_id, ctx.tenant_id, run_id, step.step_number,
                           AuditEventTypeEnum.STEP_STARTED,
                           {"trace_id": trace_id, "tool": step.tool_name, "operation": step.operation}):
            return self._failed_result(step.step_number, step.tool_name, step.operation,
                                       "AUDIT_UNAVAILABLE", "Audit store unavailable: no audit, no action",
                                       trace_id, started, outcome_unknown=False)

        if self.worker is None:
            result_status = "BLOCKED"
            error = "EXECUTOR_UNAVAILABLE"
            real_result = None
        else:
            future: Future = self.worker.submit(ctx)
            timeout = min(float(step.timeout_seconds), self.timeout_seconds)
            try:
                real_result = future.result(timeout=timeout)
                result_status = real_result.status.value
                error = real_result.error_code or ""
                if not isinstance(real_result, StepExecutionResult):
                    raise RuntimeError("Executor returned an invalid result")
            except TimeoutError:
                real_result = None
                result_status = "OUTCOME_UNKNOWN"
                error = "STEP_TIMEOUT"
            except BaseException as exc:
                logger.exception("Executor crashed for run %s step %s", run_id, step.step_number)
                real_result = None
                result_status = "OUTCOME_UNKNOWN"
                error = "EXECUTOR_CRASH"

        outcome_unknown = result_status == StepStatusEnum.OUTCOME_UNKNOWN.value or error == "STEP_TIMEOUT"
        success = result_status in {StepStatusEnum.SUCCEEDED.value, StepStatusEnum.SKIPPED_ALREADY_DONE.value}

        if real_result is not None:
            success = real_result.succeeded
            outcome_unknown = real_result.status == StepStatusEnum.OUTCOME_UNKNOWN
            evidence_ref = real_result.evidence[0].evidence_id if real_result.evidence else ""
            idempotency_key = real_result.idempotency_key
            stdout = real_result.output or {}
            stderr = real_result.message if not success else ""
        else:
            evidence_ref = ""
            idempotency_key = ""
            stdout = {}
            stderr = "Executor did not return a confirmed result"

        if success:
            event_status = AuditEventTypeEnum.STEP_FINISHED
        else:
            event_status = AuditEventTypeEnum.STEP_FINISHED
        if not self._audit(ctx.issue_id, ctx.tenant_id, run_id, step.step_number, event_status,
                           {"trace_id": trace_id, "status": result_status, "error_code": error,
                            "success": success, "outcome_unknown": outcome_unknown}):
            success = False
            outcome_unknown = True
            result_status = "OUTCOME_UNKNOWN"
            error = "AUDIT_UNAVAILABLE"

        if success:
            with self._lock:
                self._results.setdefault(run_id, {})[step.step_number] = real_result
                self._steps.setdefault(run_id, {})[step.step_number] = step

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

    def verify_step(self, step_number: int, expected: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Verify the real result for this step in the current thread's run."""
        started = time.perf_counter()
        trace_id = str(uuid.uuid4())
        run_id = str(getattr(self._thread, "run_id", self._defaults["run_id"]))

        with self._lock:
            result = (self._results.get(run_id) or {}).get(step_number)
            step = (self._steps.get(run_id) or {}).get(step_number)
            plan = self._plans.get(run_id)

        if result is None or step is None:
            if not self._audit(self._defaults["issue_id"], self._defaults["tenant_id"], run_id,
                               step_number, AuditEventTypeEnum.STEP_VERIFIED,
                               {"trace_id": trace_id, "passed": False, "status": "NO_REAL_RESULT"}):
                pass
            return {
                "step_number": step_number,
                "passed": False,
                "message": "No real execution result exists for this run and step",
                "evidence": {},
                "status": "FAILED",
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "trace_id": trace_id,
            }

        if not self._audit(result.issue_id, result.tenant_id, run_id, step_number,
                           AuditEventTypeEnum.STEP_VERIFIED,
                           {"trace_id": trace_id, "phase": "before"}):
            return {
                "step_number": step_number,
                "passed": False,
                "message": "Audit store unavailable; verification was not performed",
                "evidence": {},
                "status": "INCONCLUSIVE",
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "trace_id": trace_id,
            }

        if self.verifier is None:
            real_status = "INCONCLUSIVE"
            evidence = {}
            message = "Verifier unavailable"
            passed = False
        else:
            try:
                effective_plan = plan or ExecutionPlan.create(
                    issue_id=result.issue_id,
                    sop=SOPReference(
                        sop_id="SOP-TB-001",
                        version="1.0.0",
                        canonical_hash="0" * 64,
                        title="Track B Bridge Step",
                        tenant_id=result.tenant_id,
                    ),
                    steps=[step],
                )
                verified = self.verifier.verify(effective_plan, step, result)
                real_status = verified.result.status.value if verified.result is not None else "NOT_REQUIRED"
                evidence_ids = list(verified.result.evidence_ids) if verified.result is not None else []
                evidence = {"status": real_status, "evidence_ids": evidence_ids}
                message = verified.result.summary if verified.result is not None else verified.reason
                has_evidence = bool(evidence_ids)
                passed = real_status == "PASSED" and has_evidence

                if expected is not None:
                    observed = verified.result.observed_state if verified.result is not None else {}
                    mismatches = {key: observed.get(key) for key, value in expected.items() if observed.get(key) != value}
                    if mismatches:
                        passed = False
                        message = f"Expected verification state differs: {mismatches}"
            except BaseException as exc:
                logger.exception("Verifier crashed for run %s step %s", run_id, step_number)
                real_status = "INCONCLUSIVE"
                evidence = {}
                message = f"Verifier crashed: {type(exc).__name__}"
                passed = False

        if not self._audit(result.issue_id, result.tenant_id, run_id, step_number,
                           AuditEventTypeEnum.STEP_VERIFIED,
                           {"trace_id": trace_id, "passed": passed, "status": real_status,
                            "evidence_ids": evidence.get("evidence_ids", [])}):
            passed = False
            real_status = "INCONCLUSIVE"
            evidence = {}
            message = "Audit store unavailable after verification; fail closed"

        return {
            "step_number": step_number,
            "passed": passed,
            "message": message,
            "evidence": evidence,
            "status": real_status,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "trace_id": trace_id,
        }


class RealVerifierBridge:
    """Small verifier adapter backed by the same bridge instance as Track B execution."""

    def __init__(self, executor_bridge: RealExecutorBridge) -> None:
        if not isinstance(executor_bridge, RealExecutorBridge):
            raise TypeError("executor_bridge must be a RealExecutorBridge")
        self.bridge = executor_bridge

    def verify_step(self, step_number: int, expected: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.bridge.verify_step(step_number, expected)
