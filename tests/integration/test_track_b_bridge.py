"""Integration tests for the Track B orchestrator bridge (mock adapters only)."""

from concurrent.futures import ThreadPoolExecutor
import threading
import time

import pytest

from agents.a3_discovery import InMemoryLockManager, ToolDiscovery, synthetic_pilot_cmdb
from agents.a5_execution import InMemoryAuditSink, StepContext, StepExecutor
from agents.a6_verification import StepVerifier
from agents.track_b_bridge import RealExecutorBridge, RealVerifierBridge
from contracts.plan import ExecutionPlan, ExecutionStep
from contracts.policy import RiskLevelEnum
from contracts.sop import SOPReference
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
