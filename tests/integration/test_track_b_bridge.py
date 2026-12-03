"""Integration tests for the Track B orchestrator bridge (mock adapters only)."""

from concurrent.futures import ThreadPoolExecutor
import threading
import time

import pytest

from agents.a3_discovery import InMemoryLockManager, ToolDiscovery, synthetic_pilot_cmdb
from agents.a5_execution import InMemoryAuditSink, StepExecutor
from agents.a6_verification import StepVerifier
from agents.track_b_bridge import RealExecutorBridge, RealVerifierBridge
from contracts.plan import ExecutionPlan, ExecutionStep
from contracts.policy import RiskLevelEnum
from contracts.sop import SOPReference
from orchestrator.state_graph import create_orchestrator_graph
from tools.adapters.mock import build_mock_registry, MockFaultEnum


@pytest.fixture
def track_b():
    registry, adapters = build_mock_registry(hang_seconds=0.05)
    locks = InMemoryLockManager()
    audit = InMemoryAuditSink()
    executor = StepExecutor(registry, locks, audit, call_timeout_seconds=0.02)
    verifier = StepVerifier(registry, audit, sleep=lambda _: None, call_timeout_seconds=0.02)
    sop = SOPReference(sop_id="SOP-WIN-014", version="1.0.0", canonical_hash="0" * 64,
                       title="Restart Windows Service", tenant_id="tenant-test")
    plan = ExecutionPlan.create(issue_id="INC-2041", sop=sop, steps=[
        ExecutionStep(step_number=1, title="Restart spooler", tool_name="winrm_jea",
                      operation="restart_service", parameters={"name": "Spooler", "target_host": "PRN-SRV-01"},
                      risk_level=RiskLevelEnum.LEVEL_3_HIGH_MUTATION, timeout_seconds=1)
    ])
    discovery = ToolDiscovery(registry, synthetic_pilot_cmdb("tenant-test"), locks).discover(plan, "tenant-test")
    lease_list = locks.acquire_all(discovery.lock_keys, owner="run-test", ttl_seconds=30)
    return audit, adapters, plan, discovery, lease_list, executor, verifier


def context_for(track_b, run_id="run-test"):
    audit, _, plan, discovery, lease_list, _, _ = track_b
    return {"issue_id": plan.issue_id, "tenant_id": "tenant-test", "plan_hash": plan.plan_hash,
            "run_id": run_id, "discovery": discovery.steps[0],
            "lease": lease_list[0] if lease_list else None, "plan": plan}


def make_bridge(track_b, timeout=1.0):
    audit, _, _, _, _, executor, verifier = track_b
    bridge = RealExecutorBridge(executor=executor, verifier=verifier, audit=audit,
                                per_step_timeout_seconds=timeout)
    _, _, plan, _, _, _, _ = track_b
    bridge.set_run_context("run-test", plan.issue_id, "tenant-test", plan.plan_hash, plan)
    return bridge


def test_success_path(track_b):
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]
    result = bridge.execute_step(step, context_for(track_b))
    assert result["success"] is True
    assert result["status"] == "SUCCEEDED"
    assert result["outcome_unknown"] is False
    assert result["trace_id"] and result["idempotency_key"]


def test_adapter_error(track_b):
    track_b[1]["winrm_jea"].queue_fault("restart_service", MockFaultEnum.ERROR,
                                        error_code="SERVICE_NOT_FOUND", message="Injected")
    bridge = make_bridge(track_b)
    result = bridge.execute_step(track_b[2].steps[0], context_for(track_b))
    assert result["success"] is False
    assert result["status"] in {"FAILED", "BLOCKED", "OUTCOME_UNKNOWN"}


def test_timeout_is_outcome_unknown(track_b):
    track_b[1]["winrm_jea"].queue_fault("restart_service", MockFaultEnum.TIMEOUT_BEFORE_APPLY)
    track_b[1]["winrm_jea"].hang_seconds = 0.15
    bridge = make_bridge(track_b, timeout=0.01)
    result = bridge.execute_step(track_b[2].steps[0], context_for(track_b))
    assert result["success"] is False
    assert result["outcome_unknown"] is True


def test_verification_fails(track_b):
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]
    bridge.execute_step(step, context_for(track_b))
    track_b[1]["winrm_jea"].queue_fault("get_service", MockFaultEnum.ERROR,
                                        error_code="READ_FAILED", message="Injected read failure")
    verification = bridge.verify_step(1)
    assert verification["passed"] is False


def test_parallel_runs_do_not_leak(track_b):
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]
    bridge.execute_step(step, context_for(track_b, "run-A"))
    bridge.set_run_context("run-B", "INC-2042", "tenant-test", track_b[2].plan_hash)
    assert bridge.verify_step(1)["passed"] is False


def test_audit_failure_stops_step(track_b):
    bridge = make_bridge(track_b)
    bridge.audit.available = False
    result = bridge.execute_step(track_b[2].steps[0], context_for(track_b))
    assert result["success"] is False
    assert result["status"] in {"BLOCKED", "OUTCOME_UNKNOWN"}


def test_bad_step_input_rejected(track_b):
    bridge = make_bridge(track_b)
    result = bridge.execute_step({"step_number": 0}, context_for(track_b))
    assert result["success"] is False
    assert result["status"] in {"BLOCKED", "OUTCOME_UNKNOWN"}


def test_full_graph_completed_and_needs_human(track_b):
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]
    state = {"workflow_state": "RECEIVED", "issue_id": "INC-2041", "environment": "DEV",
             "mode": "POLICY_BASED", "plan": {"plan_hash": track_b[2].plan_hash,
             "sop": {"sop_id": "SOP-WIN-014", "canonical_hash": "0" * 64},
             "steps": [{"step_number": 1, "title": "Restart spooler", "tool_name": "winrm_jea",
                        "operation": "restart_service", "parameters": {"name": "Spooler", "target_host": "PRN-SRV-01"},
                        "risk_level": 1, "timeout_seconds": 1}]}}

    graph = create_orchestrator_graph(executor=bridge, verifier=bridge, interrupt_on_approval=False)
    bridge.set_run_context("run-test", "INC-2041", "tenant-test", track_b[2].plan_hash, track_b[2])
    completed = graph.invoke(state)
    assert completed["workflow_state"] == "COMPLETED"

    track_b[1]["winrm_jea"].queue_fault("restart_service", MockFaultEnum.ERROR,
                                        error_code="INVALID_REQUEST", message="Injected failure")
    bridge.set_run_context("run-failed", "INC-2042", "tenant-test", track_b[2].plan_hash, track_b[2])
    failed_state = {**state, "issue_id": "INC-2042", "plan": {**state["plan"]}}
    failed = graph.invoke(failed_state)
    assert failed["workflow_state"] == "NEEDS_HUMAN"


def test_bridge_overhead_under_50ms(track_b):
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]
    times = []
    for _ in range(5):
        started = time.perf_counter()
        bridge.execute_step(step, context_for(track_b))
        times.append((time.perf_counter() - started) * 1000)
    assert sum(times) / len(times) < 50


def test_no_executor_and_verifier_wrapper(track_b):
    bridge = RealExecutorBridge(audit=track_b[0], per_step_timeout_seconds=1)
    step = track_b[2].steps[0]
    bridge.set_run_context("run-none", "INC-2041", "tenant-test", track_b[2].plan_hash, track_b[2])
    result = bridge.execute_step(step, context_for(track_b))
    assert result["status"] == "BLOCKED"
    assert RealVerifierBridge(bridge).verify_step(1)["passed"] is False


def test_bad_context_and_expected_mismatch(track_b):
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]
    assert bridge.execute_step(step, object())["success"] is False
    bridge.execute_step(step, context_for(track_b))
    assert bridge.verify_step(1, {"status": "FAILED"})["passed"] is False


def test_verifier_unavailable_and_audit_failure(track_b):
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]
    bridge.execute_step(step, context_for(track_b))
    bridge.verifier = None
    assert bridge.verify_step(1)["passed"] is False
    bridge.audit.available = False
    assert bridge.verify_step(1)["passed"] is False


def test_constructor_validation_and_context_mismatch(track_b):
    audit = track_b[0]
    with pytest.raises(TypeError):
        RealExecutorBridge(executor=object(), audit=audit)
    with pytest.raises(ValueError):
        RealExecutorBridge(audit=None)

    bridge = make_bridge(track_b)
    with pytest.raises(ValueError):
        bridge.set_run_context("", "INC-2041", "tenant-test")

    other_step = ExecutionStep(step_number=2, title="Other step", tool_name="monitoring",
                               operation="check_sql", parameters={"instance": "PROD-SQL-01"},
                               timeout_seconds=1)
    real_ctx = bridge._context(track_b[2].steps[0], context_for(track_b))
    with pytest.raises(ValueError):
        bridge._context(other_step, real_ctx)


def test_worker_alias_and_step_context(track_b):
    audit, _, plan, _, _, executor, verifier = track_b
    from agents.a5_execution import ExecutorWorker
    executor.locks.release_all("run-test")
    worker = ExecutorWorker(executor)
    bridge = RealExecutorBridge(executor_worker=worker, step_verifier=verifier,
                                audit_sink=audit, timeout_seconds=0.5)
    bridge.set_run_context("run-alias", plan.issue_id, "tenant-test", plan.plan_hash, plan)
    step = plan.steps[0]
    ctx = bridge._context(step, {"run_id": "run-alias", "issue_id": plan.issue_id,
                                  "tenant_id": "tenant-test", "plan_hash": plan.plan_hash,
                                  "plan": plan})
    result = bridge.execute_step(step, ctx)
    assert result["success"] is True
    worker.shutdown()


def test_executor_crash_returns_outcome_unknown(track_b):
    bridge = make_bridge(track_b)

    class CrashingWorker:
        executor = bridge.executor

        def submit(self, ctx):
            class Crashed:
                def result(self, timeout):
                    raise RuntimeError("crash")
            return Crashed()

    bridge.worker = CrashingWorker()
    result = bridge.execute_step(track_b[2].steps[0], context_for(track_b))
    assert result["success"] is False
    assert result["outcome_unknown"] is True
