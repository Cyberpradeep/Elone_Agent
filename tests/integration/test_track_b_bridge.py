"""Integration tests for the Track B orchestrator bridge (mock adapters only)."""

from concurrent.futures import Future, ThreadPoolExecutor
import logging
import threading
import time

import pytest

from agents.a3_discovery import InMemoryLockManager, LockConflictError, ToolDiscovery, synthetic_pilot_cmdb
from agents.a5_execution import InMemoryAuditSink, StepContext, StepExecutor
from agents.a6_verification import StepVerifier
from agents.track_b_bridge import RealExecutorBridge, RealVerifierBridge
from contracts.plan import ExecutionPlan, ExecutionStep
from contracts.policy import RiskLevelEnum
from contracts.sop import SOPReference
from contracts.verification import StepVerification
from orchestrator.state_graph import create_orchestrator_graph
from tools.adapters.mock import build_mock_registry, MockFaultEnum
from hub_client.mock_hub import MockHubService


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
                                cmdb=synthetic_pilot_cmdb("tenant-test"),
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
    assert result["status"] == "BLOCKED"


def test_bad_step_input_rejected(track_b):
    bridge = make_bridge(track_b)
    result = bridge.execute_step({"step_number": 0}, context_for(track_b))
    assert result["success"] is False
    assert result["status"] in {"BLOCKED", "OUTCOME_UNKNOWN"}


def test_full_graph_completed_and_needs_human(track_b):
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]
    state = {
        "workflow_state": "RECEIVED",
        "issue_id": "INC-2041",
        "environment": "DEV",
        "mode": "POLICY_BASED",
        "approval_status": "APPROVED",
        "plan": {
            "plan_hash": track_b[2].plan_hash,
            "sop": {"sop_id": "SOP-WIN-014", "canonical_hash": "0" * 64},
            "steps": [{
                "step_number": 1,
                "title": "Restart spooler",
                "tool_name": "winrm_jea",
                "operation": "restart_service",
                "parameters": {"name": "Spooler", "target_host": "PRN-SRV-01"},
                "risk_level": 3,
                "timeout_seconds": 1,
            }],
        },
    }

    hub = MockHubService()
    sop_status = hub.get_sop_status("SOP-WIN-014")
    state["plan"]["sop"]["canonical_hash"] = sop_status["canonical_hash"]
    graph = create_orchestrator_graph(executor=bridge, verifier=bridge, hub_service=hub,
                                      interrupt_on_approval=False)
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
    with pytest.raises(ValueError):
        bridge.set_run_context("run-no-plan", "INC-2041", "tenant-test")

    other_step = ExecutionStep(step_number=2, title="Other step", tool_name="monitoring",
                               operation="check_sql", parameters={"instance": "PROD-SQL-01"},
                               timeout_seconds=1)
    real_ctx = bridge._context(track_b[2].steps[0], context_for(track_b))
    mismatch_ctx = StepContext(issue_id=real_ctx.issue_id, tenant_id=real_ctx.tenant_id,
                               plan_hash=real_ctx.plan_hash, run_id=real_ctx.run_id,
                               step=other_step, discovery=real_ctx.discovery, lease=real_ctx.lease)
    with pytest.raises(ValueError):
        bridge._context(track_b[2].steps[0], mismatch_ctx)


def test_worker_alias_and_step_context(track_b):
    audit, _, plan, _, _, executor, verifier = track_b
    from agents.a5_execution import ExecutorWorker
    executor.locks.release_all("run-test")
    worker = ExecutorWorker(executor)
    bridge = RealExecutorBridge(executor_worker=worker, step_verifier=verifier,
                                audit_sink=audit, cmdb=synthetic_pilot_cmdb("tenant-test"),
                                timeout_seconds=0.5)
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


def test_execute_step_without_context_is_blocked(track_b):
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]
    before = list(track_b[1]["winrm_jea"].calls)
    bridge._bound_runs.clear()
    result = bridge.execute_step(step)
    assert result["status"] == "BLOCKED"
    assert result["stderr"] == "MISSING_RUN_CONTEXT"
    assert list(track_b[1]["winrm_jea"].calls) == before


def test_real_threads_parallel_runs_and_cross_thread_verify(track_b):
    track_b[5].locks.release_all("run-test")
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]

    def execute(run_id, issue_id):
        bridge.set_run_context(run_id, issue_id, "tenant-test", track_b[2].plan_hash, track_b[2])
        ctx = {"run_id": run_id, "issue_id": issue_id, "tenant_id": "tenant-test",
               "plan_hash": track_b[2].plan_hash, "plan": track_b[2]}
        return bridge.execute_step(step, ctx)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(execute, "run-A", "INC-2041")
        b = pool.submit(execute, "run-B", "INC-2042")
        ra, rb = a.result(), b.result()

    assert ra["success"] is True
    assert rb["success"] is False

    def verify(run_id):
        return bridge.verify_step(1, run_id=run_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        va = pool.submit(verify, "run-A")
        vb = pool.submit(verify, "run-B")
        assert va.result()["passed"] is True
        assert vb.result()["passed"] is False


def test_second_run_same_host_after_first_release(track_b):
    track_b[5].locks.release_all("run-test")
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]
    bridge.set_run_context("run-one", "INC-2041", "tenant-test", track_b[2].plan_hash, track_b[2])
    first = bridge.execute_step(step, {"run_id": "run-one", "issue_id": "INC-2041",
                                        "tenant_id": "tenant-test", "plan_hash": track_b[2].plan_hash,
                                        "plan": track_b[2]})
    assert first["success"] is True
    bridge.release_run("run-one")

    bridge.set_run_context("run-two", "INC-2042", "tenant-test", track_b[2].plan_hash, track_b[2])
    second = bridge.execute_step(step, {"run_id": "run-two", "issue_id": "INC-2042",
                                         "tenant_id": "tenant-test", "plan_hash": track_b[2].plan_hash,
                                         "plan": track_b[2]})
    assert second["success"] is True


def test_missing_discovery_and_lease_fail_closed(track_b):
    audit, _, plan, _, _, executor, verifier = track_b
    bridge = RealExecutorBridge(executor=executor, verifier=verifier, audit=audit,
                                per_step_timeout_seconds=1)
    bridge.set_run_context("run-no-cmdb", plan.issue_id, "tenant-test", plan.plan_hash, plan)
    step = plan.steps[0]
    result = bridge.execute_step(step, {"run_id": "run-no-cmdb"})
    assert result["status"] == "BLOCKED"
    assert result["stderr"] == "DISCOVERY_REQUIRED"


def test_missing_lease_and_release_run(track_b):
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]
    bridge.set_run_context("run-no-lease", track_b[2].issue_id, "tenant-test", track_b[2].plan_hash, track_b[2])
    result = bridge.execute_step(step, {"run_id": "run-no-lease", "issue_id": track_b[2].issue_id,
                                         "tenant_id": "tenant-test", "plan_hash": track_b[2].plan_hash,
                                         "discovery": track_b[3].steps[0], "lease": None,
                                         "plan": track_b[2]})
    assert result["success"] is False
    bridge.release_run("run-no-lease")


def test_verify_missing_run_context(track_b):
    bridge = make_bridge(track_b)
    bridge._bound_runs.clear()
    result = bridge.verify_step(1, run_id="missing-run")
    assert result["passed"] is False
    assert result["status"] == "MISSING_RUN_CONTEXT"


def test_timeout_and_crash_branches(track_b):
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]

    class TimeoutFuture:
        def result(self, timeout):
            raise TimeoutError()

    class TimeoutWorker:
        def submit(self, ctx):
            return TimeoutFuture()

    bridge.worker = TimeoutWorker()
    timed = bridge.execute_step(step, context_for(track_b))
    assert timed["outcome_unknown"] is True

    class CrashVerifier:
        def verify(self, plan, step, result):
            raise RuntimeError("crash")

    bridge.worker = make_bridge(track_b).worker
    bridge.execute_step(step, context_for(track_b))
    bridge.verifier = CrashVerifier()
    crashed = bridge.verify_step(1)
    assert crashed["passed"] is False


def test_worker_unavailable_branch(track_b):
    audit, _, plan, _, _, executor, verifier = track_b
    bridge = RealExecutorBridge(executor=None, verifier=verifier, audit=audit,
                                cmdb=synthetic_pilot_cmdb("tenant-test"), per_step_timeout_seconds=1)
    bridge.set_run_context("run-none-worker", plan.issue_id, "tenant-test", plan.plan_hash, plan)
    result = bridge.execute_step(plan.steps[0], {"run_id": "run-none-worker",
                                                 "issue_id": plan.issue_id,
                                                 "tenant_id": "tenant-test",
                                                 "plan_hash": plan.plan_hash,
                                                 "plan": plan})
    assert result["status"] == "BLOCKED"


def test_invalid_discovery_and_context_branches(track_b):
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]
    invalid = bridge.execute_step(step, {"run_id": "run-test", "issue_id": "INC-2041",
                                          "tenant_id": "tenant-test", "plan_hash": track_b[2].plan_hash,
                                          "discovery": object()})
    assert invalid["status"] == "BLOCKED"

    mismatch = bridge.execute_step(step, StepContext(issue_id="INC-2041", tenant_id="tenant-test",
                                                     plan_hash=track_b[2].plan_hash,
                                                     run_id="run-test", step=track_b[2].steps[0],
                                                     discovery=object()))
    assert mismatch["status"] == "BLOCKED"


def test_remaining_strict_branches(track_b):
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]

    mismatch = StepContext(issue_id="INC-2041", tenant_id="tenant-test",
                           plan_hash=track_b[2].plan_hash, run_id="run-test",
                           step=ExecutionStep(step_number=2, title="Other step", tool_name="monitoring",
                                              operation="check_sql", parameters={"instance": "PROD-SQL-01"}),
                           discovery=track_b[3].steps[0])
    resolved, error = bridge._resolve_context(mismatch, step)
    assert resolved is None and error == "MISSING_RUN_CONTEXT"

    assert bridge.execute_step({"step_number": 0})["status"] == "BLOCKED"

    bridge.audit.available = False
    result = bridge.execute_step(step, context_for(track_b))
    assert result["status"] == "BLOCKED"

    for lease in list(bridge._acquired_leases.get("run-test", [])):
        bridge.locks.release(lease)


def test_three_successful_issues_release_run_and_reuse_bridge(track_b):
    track_b[5].locks.release_all("run-test")
    bridge = make_bridge(track_b)
    bridge.release_run("run-test")
    step = track_b[2].steps[0]
    hub = MockHubService()
    canonical_hash = hub.get_sop_status("SOP-WIN-014")["canonical_hash"]
    graph = create_orchestrator_graph(executor=bridge, verifier=bridge, hub_service=hub,
                                      interrupt_on_approval=False)

    for index, issue_id in enumerate(("INC-2041", "INC-2042", "INC-2043"), start=1):
        run_id = f"run-three-{index}"
        plan = ExecutionPlan.create(issue_id=issue_id, sop=SOPReference(
            sop_id="SOP-WIN-014", version="1.0.0", canonical_hash=canonical_hash,
            title="Print Spooler Recovery", tenant_id="tenant-test"), steps=[step])
        bridge.set_run_context(run_id, issue_id, "tenant-test", plan.plan_hash, plan)
        state = {
            "workflow_state": "RECEIVED", "issue_id": issue_id, "environment": "DEV",
            "mode": "POLICY_BASED", "approval_status": "APPROVED",
            "plan": {"plan_hash": plan.plan_hash,
                     "sop": {"sop_id": "SOP-WIN-014", "canonical_hash": canonical_hash},
                     "steps": [{"step_number": 1, "title": "Restart spooler", "tool_name": "winrm_jea",
                                "operation": "restart_service", "parameters": {"name": "Spooler", "target_host": "PRN-SRV-01"},
                                "risk_level": 3, "timeout_seconds": 1}]},
        }
        completed = graph.invoke(state)
        assert completed["workflow_state"] == "COMPLETED"
        bridge.release_run(run_id)

    bridge = make_bridge(track_b)
    bridge.release_run("run-test")


def test_two_bound_runs_contextless_execute_is_blocked(track_b):
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]
    bridge.set_run_context("run-one", "INC-2041", "tenant-test", track_b[2].plan_hash, track_b[2])
    bridge.set_run_context("run-two", "INC-2042", "tenant-test", track_b[2].plan_hash, track_b[2])
    before = list(track_b[1]["winrm_jea"].calls)
    audit_before = list(track_b[0].events)

    result = bridge.execute_step(step)

    assert result["status"] == "BLOCKED"
    assert list(track_b[1]["winrm_jea"].calls) == before
    assert list(track_b[0].events) == audit_before


def test_lease_held_through_verify_and_released_after(track_b):
    track_b[5].locks.release_all("run-test")
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]
    bridge.set_run_context("run-lease", "INC-2041", "tenant-test", track_b[2].plan_hash, track_b[2])

    lease = track_b[5].locks.acquire_all(track_b[3].lock_keys, owner="run-lease", ttl_seconds=30)[0]
    ctx = {"run_id": "run-lease", "issue_id": "INC-2041", "tenant_id": "tenant-test",
           "plan_hash": track_b[2].plan_hash, "plan": track_b[2]}
    result = bridge.execute_step(step, ctx)
    assert result["success"] is True
    lease = next(iter(bridge._acquired_leases["run-lease"]))
    assert track_b[5].locks.validate(lease) is None

    verification = bridge.verify_step(1, run_id="run-lease")
    assert verification["passed"] is True
    assert "run-lease" not in bridge._acquired_leases


def test_audit_failure_after_action_is_fail_closed(track_b):
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]

    class FailFinishedAudit:
        def __init__(self, sink):
            self.sink = sink
            self.fail_finished = False
        def record(self, event_type, issue_id, tenant_id, actor, payload):
            if self.fail_finished and event_type.value == "STEP_FINISHED":
                raise RuntimeError("audit write failed after action")
            return self.sink.record(event_type, issue_id, tenant_id, actor, payload)

    fail_sink = FailFinishedAudit(bridge.audit)
    bridge.audit = fail_sink
    fail_sink.fail_finished = True
    result = bridge.execute_step(step, context_for(track_b))
    assert result["success"] is False
    assert result["outcome_unknown"] is True


def test_verify_without_bound_plan_is_inconclusive(track_b):
    bridge = make_bridge(track_b)
    step = track_b[2].steps[0]
    result = bridge.execute_step(step, context_for(track_b))
    assert result["success"] is True
    bridge._plans.pop("run-test", None)

    verification = bridge.verify_step(1, run_id="run-test")
    assert verification["passed"] is False
    assert verification["status"] == "INCONCLUSIVE"


# ---------------------------------------------------------------------------
# PR #4 review: read-only steps pass without a check; leases released safely
# ---------------------------------------------------------------------------

SERVICE = {"name": "Spooler", "target_host": "PRN-SRV-01"}


def _two_step_plan(canonical_hash="0" * 64, issue_id="INC-2041"):
    sop = SOPReference(sop_id="SOP-WIN-014", version="1.0.0", canonical_hash=canonical_hash,
                       title="Print Spooler Recovery", tenant_id="tenant-test")
    return ExecutionPlan.create(issue_id=issue_id, sop=sop, steps=[
        ExecutionStep(step_number=1, title="Read spooler", tool_name="winrm_jea", operation="get_service",
                      parameters=dict(SERVICE), risk_level=RiskLevelEnum.LEVEL_1_READONLY, timeout_seconds=1),
        ExecutionStep(step_number=2, title="Restart spooler", tool_name="winrm_jea", operation="restart_service",
                      parameters=dict(SERVICE), risk_level=RiskLevelEnum.LEVEL_3_HIGH_MUTATION, timeout_seconds=1),
    ])


def _bridge_for(track_b, run_id, plan, timeout=1.0):
    """A bridge with exactly one bound run and no fixture-held lease on the host."""
    audit, _, _, _, _, executor, verifier = track_b
    executor.locks.release_all("run-test")
    bridge = RealExecutorBridge(executor=executor, verifier=verifier, audit=audit,
                                cmdb=synthetic_pilot_cmdb("tenant-test"), per_step_timeout_seconds=timeout)
    bridge.set_run_context(run_id, plan.issue_id, "tenant-test", plan.plan_hash, plan)
    return bridge


def _ctx(run_id, plan):
    return {"run_id": run_id, "issue_id": plan.issue_id, "tenant_id": "tenant-test",
            "plan_hash": plan.plan_hash, "plan": plan}


def _host_key(track_b):
    return track_b[3].lock_keys[0]


def _missing_service_plan():
    """Restarting a service that does not exist fails definitely (non-retryable, nothing changed)."""
    sop = SOPReference(sop_id="SOP-WIN-014", version="1.0.0", canonical_hash="0" * 64,
                       title="Restart missing service", tenant_id="tenant-test")
    return ExecutionPlan.create(issue_id="INC-2041", sop=sop, steps=[
        ExecutionStep(step_number=1, title="Restart missing", tool_name="winrm_jea", operation="restart_service",
                      parameters={"name": "NoSuchSvc", "target_host": "PRN-SRV-01"},
                      risk_level=RiskLevelEnum.LEVEL_3_HIGH_MUTATION, timeout_seconds=1)])


def _key_for(track_b, plan):
    found = ToolDiscovery(track_b[5].registry, synthetic_pilot_cmdb("tenant-test"), track_b[5].locks)
    return found.discover(plan, "tenant-test").steps[0]


def _wait_until(predicate, seconds=2.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


class _FailingAudit:
    """Wraps the sink and fails one chosen event type (optionally only one phase)."""

    def __init__(self, sink, event_value, phase=None):
        self.sink, self.event_value, self.phase, self.armed = sink, event_value, phase, False

    def record(self, event_type, issue_id, tenant_id, actor, payload):
        if self.armed and event_type.value == self.event_value and (
                self.phase is None or payload.get("phase") == self.phase):
            raise RuntimeError("audit store down")
        return self.sink.record(event_type, issue_id, tenant_id, actor, payload)


class _GatedWorker:
    """Runs the real executor only after the test opens the gate, so a step can outlive its timeout."""

    def __init__(self, executor):
        self.executor = executor
        self.gate = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.futures = []

    def submit(self, ctx):
        def run():
            self.gate.wait(5)
            return self.executor.execute_step(ctx)
        future = self.pool.submit(run)
        self.futures.append(future)
        return future


def test_read_only_then_restart_plan_completes_through_graph(track_b):
    hub = MockHubService()
    plan = _two_step_plan(hub.get_sop_status("SOP-WIN-014")["canonical_hash"])
    bridge = _bridge_for(track_b, "run-two-step", plan)
    graph = create_orchestrator_graph(executor=bridge, verifier=bridge, hub_service=hub,
                                      interrupt_on_approval=False)
    state = {
        "workflow_state": "RECEIVED", "issue_id": plan.issue_id, "environment": "DEV",
        "mode": "POLICY_BASED", "approval_status": "APPROVED",
        "plan": {"plan_hash": plan.plan_hash,
                 "sop": {"sop_id": "SOP-WIN-014", "canonical_hash": plan.sop.canonical_hash},
                 "steps": [{"step_number": s.step_number, "title": s.title, "tool_name": s.tool_name,
                            "operation": s.operation, "parameters": dict(s.parameters),
                            "risk_level": int(s.risk_level), "timeout_seconds": 1} for s in plan.steps]},
    }

    final = graph.invoke(state)

    assert final["workflow_state"] == "COMPLETED"
    read_check, restart_check = final["verification_results"]
    assert read_check["passed"] is True and read_check["status"] == "NOT_REQUIRED"
    assert read_check["evidence"]["evidence_ids"]
    assert restart_check["passed"] is True and restart_check["status"] == "PASSED"
    assert track_b[5].locks.holder(_host_key(track_b)) is None


def test_read_only_step_without_evidence_does_not_pass(track_b):
    plan = _two_step_plan()
    bridge = _bridge_for(track_b, "run-read", plan)
    assert bridge.execute_step(plan.steps[0], _ctx("run-read", plan))["success"] is True
    assert bridge.verify_step(1, run_id="run-read")["passed"] is True

    key = ("tenant-test", plan.issue_id, "run-read", 1)
    bridge._results[key] = bridge._results[key].model_copy(update={"evidence": []})
    verification = bridge.verify_step(1, run_id="run-read")

    assert verification["passed"] is False
    assert verification["status"] == "NOT_REQUIRED"
    assert "not accepted" in verification["message"]


def test_read_only_pass_requires_success_and_registry(track_b, monkeypatch):
    plan = _two_step_plan()
    bridge = _bridge_for(track_b, "run-read", plan)
    bridge.execute_step(plan.steps[0], _ctx("run-read", plan))
    key = ("tenant-test", plan.issue_id, "run-read", 1)
    stored = bridge._results[key]

    bridge._results[key] = stored.model_copy(update={"status": stored.status.__class__("FAILED")})
    assert bridge._read_only_evidence_ids(plan.steps[0], bridge._results[key]) == []
    bridge._results[key] = stored

    registry = bridge.executor.registry
    monkeypatch.setattr(registry, "get_spec", lambda name: (_ for _ in ()).throw(ValueError("unknown tool")))
    assert bridge.verify_step(1, run_id="run-read")["passed"] is False
    monkeypatch.setattr(registry, "get_spec", lambda name: (_ for _ in ()).throw(RuntimeError("registry down")))
    assert bridge.verify_step(1, run_id="run-read")["passed"] is False
    monkeypatch.undo()

    bridge.executor = None
    assert bridge.verify_step(1, run_id="run-read")["passed"] is False


def test_not_required_for_state_changing_step_does_not_pass(track_b):
    plan = _two_step_plan()
    bridge = _bridge_for(track_b, "run-change", plan)

    class NoCheckVerifier:
        def verify(self, plan, step, result):
            return StepVerification(step_number=step.step_number, required=False, reason="No check configured")

    bridge.verifier = NoCheckVerifier()
    assert bridge.execute_step(plan.steps[1], _ctx("run-change", plan))["success"] is True
    verification = bridge.verify_step(2, run_id="run-change")
    assert verification["passed"] is False
    assert verification["status"] == "NOT_REQUIRED"


def test_failed_restart_releases_lease_at_once(track_b):
    plan = _missing_service_plan()
    key = _key_for(track_b, plan).resource_key
    bridge = _bridge_for(track_b, "run-fail", plan)

    result = bridge.execute_step(plan.steps[0], _ctx("run-fail", plan))

    assert result["status"] == "FAILED" and result["outcome_unknown"] is False
    assert track_b[5].locks.holder(key) is None
    assert "run-fail" not in bridge._acquired_leases
    taken = track_b[5].locks.acquire(key, "run-other")  # Another run gets the host at once
    assert taken.owner == "run-other"


def test_blocked_without_worker_releases_lease(track_b):
    plan = _two_step_plan()
    bridge = _bridge_for(track_b, "run-blocked", plan)
    bridge.worker = None
    result = bridge.execute_step(plan.steps[1], _ctx("run-blocked", plan))
    assert result["status"] == "BLOCKED"
    assert track_b[5].locks.holder(_host_key(track_b)) is None


def test_caller_provided_lease_is_not_released_by_bridge(track_b):
    plan = _missing_service_plan()
    found = _key_for(track_b, plan)
    bridge = _bridge_for(track_b, "run-caller", plan)
    lease = track_b[5].locks.acquire(found.resource_key, "run-caller")
    context = {**_ctx("run-caller", plan), "discovery": found, "lease": lease}
    assert bridge.execute_step(plan.steps[0], context)["status"] == "FAILED"
    track_b[5].locks.validate(lease)  # Still held: the caller owns it


def test_audit_failure_before_verify_releases_lease(track_b):
    plan = _two_step_plan()
    bridge = _bridge_for(track_b, "run-audit", plan)
    assert bridge.execute_step(plan.steps[1], _ctx("run-audit", plan))["success"] is True
    assert track_b[5].locks.holder(_host_key(track_b)).owner == "run-audit"

    failing = _FailingAudit(bridge.audit, "STEP_VERIFIED", phase="before")
    bridge.audit, failing.armed = failing, True
    verification = bridge.verify_step(2, run_id="run-audit")

    assert verification["passed"] is False and verification["status"] == "INCONCLUSIVE"
    assert track_b[5].locks.holder(_host_key(track_b)) is None
    assert "run-audit" not in bridge._acquired_leases


def test_audit_failure_after_action_releases_lease(track_b):
    plan = _two_step_plan()
    bridge = _bridge_for(track_b, "run-after", plan)
    failing = _FailingAudit(bridge.audit, "STEP_FINISHED")
    bridge.audit, failing.armed = failing, True
    result = bridge.execute_step(plan.steps[1], _ctx("run-after", plan))
    assert result["success"] is False and result["outcome_unknown"] is True
    assert track_b[5].locks.holder(_host_key(track_b)) is None


def test_verify_without_stored_result_releases_lease(track_b):
    plan = _two_step_plan()
    bridge = _bridge_for(track_b, "run-none", plan)
    lease = track_b[5].locks.acquire(_host_key(track_b), "run-none")
    bridge._acquired_leases["run-none"] = [lease]
    verification = bridge.verify_step(2, run_id="run-none")
    assert verification["passed"] is False
    assert track_b[5].locks.holder(_host_key(track_b)) is None


def test_timeout_holds_lease_until_background_call_ends(track_b):
    plan = _two_step_plan()
    bridge = _bridge_for(track_b, "run-slow", plan, timeout=0.05)
    worker = _GatedWorker(bridge.executor)
    bridge.worker = worker
    key = _host_key(track_b)
    try:
        result = bridge.execute_step(plan.steps[1], _ctx("run-slow", plan))
        assert result["outcome_unknown"] is True and result["status"] == "OUTCOME_UNKNOWN"

        # The action may still be running: the lease stays, even through verify_step
        assert track_b[5].locks.holder(key).owner == "run-slow"
        assert bridge.verify_step(2, run_id="run-slow")["passed"] is False
        assert track_b[5].locks.holder(key).owner == "run-slow"
        with pytest.raises(LockConflictError):
            track_b[5].locks.acquire(key, "run-other")
        # The same run cannot start a second action on the host while the first may be running
        retry = bridge.execute_step(plan.steps[1], _ctx("run-slow", plan))
        assert retry["status"] == "BLOCKED" and retry["stderr"] == "ACTION_IN_FLIGHT"

        worker.gate.set()
        worker.futures[0].result(timeout=5)
        assert _wait_until(lambda: track_b[5].locks.holder(key) is None)
        assert _wait_until(lambda: not bridge._inflight)
        assert track_b[5].locks.acquire(key, "run-other").owner == "run-other"
    finally:
        worker.gate.set()
        worker.pool.shutdown(wait=True)


def test_crashed_future_releases_lease_when_done(track_b):
    plan = _two_step_plan()
    bridge = _bridge_for(track_b, "run-crash", plan)

    class CrashWorker:
        def submit(self, ctx):
            future = Future()
            future.set_exception(RuntimeError("worker crashed"))
            return future

    bridge.worker = CrashWorker()
    result = bridge.execute_step(plan.steps[1], _ctx("run-crash", plan))
    assert result["outcome_unknown"] is True
    assert track_b[5].locks.holder(_host_key(track_b)) is None
    assert not bridge._inflight


def test_executor_reported_unknown_leaves_lease_to_ttl(track_b):
    plan = _two_step_plan()
    bridge = _bridge_for(track_b, "run-unknown", plan)
    assert bridge.execute_step(plan.steps[1], _ctx("run-unknown", plan))["success"] is True
    real = bridge._results[("tenant-test", plan.issue_id, "run-unknown", 2)]
    bridge.verify_step(2, run_id="run-unknown")
    unknown = real.model_copy(update={"status": real.status.__class__("OUTCOME_UNKNOWN"),
                                      "error_code": "OUTCOME_UNKNOWN"})

    class UnknownWorker:
        def submit(self, ctx):
            future = Future()
            future.set_result(unknown)
            return future

    bridge.worker = UnknownWorker()
    result = bridge.execute_step(plan.steps[1], _ctx("run-unknown", plan))
    assert result["outcome_unknown"] is True
    key = _host_key(track_b)
    assert track_b[5].locks.holder(key).owner == "run-unknown"
    bridge.verify_step(2, run_id="run-unknown")
    bridge.release_run("run-unknown")
    assert track_b[5].locks.holder(key).owner == "run-unknown"  # Only the TTL frees it


def test_unobservable_future_leaves_lease_to_ttl(track_b, caplog):
    plan = _two_step_plan()
    bridge = _bridge_for(track_b, "run-opaque", plan)

    class OpaqueFuture:
        def result(self, timeout):
            raise TimeoutError()

    class OpaqueWorker:
        def submit(self, ctx):
            return OpaqueFuture()

    class BrokenCallbackFuture(Future):
        def result(self, timeout=None):
            raise TimeoutError()

        def add_done_callback(self, fn):
            raise RuntimeError("cannot watch")

    bridge.worker = OpaqueWorker()
    with caplog.at_level(logging.WARNING):
        assert bridge.execute_step(plan.steps[1], _ctx("run-opaque", plan))["outcome_unknown"] is True
    assert track_b[5].locks.holder(_host_key(track_b)).owner == "run-opaque"
    assert "left to expire by TTL" in caplog.text

    track_b[5].locks.release_all("run-opaque")
    bridge.worker = type("W", (), {"submit": lambda self, ctx: BrokenCallbackFuture()})()
    assert bridge.execute_step(plan.steps[1], _ctx("run-opaque", plan))["outcome_unknown"] is True
    assert track_b[5].locks.holder(_host_key(track_b)).owner == "run-opaque"
    assert "could not watch" in caplog.text


def test_lease_release_failure_is_logged(track_b, monkeypatch, caplog):
    plan = _missing_service_plan()
    bridge = _bridge_for(track_b, "run-relfail", plan)
    monkeypatch.setattr(bridge.locks, "release", lambda lease: (_ for _ in ()).throw(RuntimeError("store down")))
    result = bridge.execute_step(plan.steps[0], _ctx("run-relfail", plan))
    assert result["status"] == "FAILED"
    assert "Failed to release lease" in caplog.text
