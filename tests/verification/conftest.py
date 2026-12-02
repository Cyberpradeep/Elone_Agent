"""Full Track B pipeline for verification tests: discovery -> executor -> verifier -> final status."""

from types import SimpleNamespace

import pytest

from agents.a3_discovery import InMemoryLockManager, ToolDiscovery, synthetic_pilot_cmdb
from agents.a5_execution import InMemoryAuditSink, StepContext, StepExecutor
from agents.a6_verification import StepVerifier, decide_final_status
from contracts.plan import ExecutionPlan, ExecutionStep
from contracts.policy import RiskLevelEnum
from contracts.sop import SOPReference
from orchestrator.kill_switch import KillSwitch
from tools.adapters.mock import build_mock_registry

TENANT = "tenant-northwind"
L1, L2, L3 = RiskLevelEnum.LEVEL_1_READONLY, RiskLevelEnum.LEVEL_2_LOW_MUTATION, RiskLevelEnum.LEVEL_3_HIGH_MUTATION


def make_plan(issue_id, sop_id, *steps):
    sop = SOPReference(sop_id=sop_id, version="1.0.0", canonical_hash="a" * 64, title="Synthetic SOP",
                       tenant_id=TENANT)
    built = [
        ExecutionStep(step_number=i, title=f"Step {i}", tool_name=t, operation=o, parameters=p, risk_level=r)
        for i, (t, o, p, r) in enumerate(steps, start=1)
    ]
    return ExecutionPlan.create(issue_id=issue_id, sop=sop, steps=built)


@pytest.fixture
def pipeline():
    def build(exclude=(), **verifier_kwargs):
        registry, adapters = build_mock_registry(exclude=exclude, hang_seconds=0.3)
        locks, audit, sleeps = InMemoryLockManager(), InMemoryAuditSink(), []
        executor = StepExecutor(registry, locks, audit, kill_switch=KillSwitch(), sleep=sleeps.append,
                                rng=lambda: 0.5, call_timeout_seconds=0.05)
        verifier_kwargs.setdefault("sleep", sleeps.append)
        verifier = StepVerifier(registry, audit, **verifier_kwargs)
        discovery = ToolDiscovery(registry, synthetic_pilot_cmdb(TENANT), locks)
        ns = SimpleNamespace(registry=registry, adapters=adapters, audit=audit, sleeps=sleeps, executor=executor,
                             verifier=verifier, discovery=discovery, locks=locks)

        def execute(plan, run_id="run-1"):
            report = discovery.discover(plan, TENANT)
            leases = {l.resource_key: l for l in discovery.acquire_locks(report, run_id)}
            results = []
            for step, sd in zip(plan.steps, report.steps):
                ctx = StepContext(issue_id=plan.issue_id, tenant_id=TENANT, plan_hash=plan.plan_hash, run_id=run_id,
                                  step=step, discovery=sd, lease=leases.get(sd.resource_key))
                results.append(executor.execute_step(ctx))
            return results

        def run(plan, run_id="run-1"):
            results = execute(plan, run_id)
            verifications = [verifier.verify(plan, s, r) for s, r in zip(plan.steps, results)]
            outcome = decide_final_status(plan.issue_id, TENANT, plan, results, verifications)
            return SimpleNamespace(results=results, verifications=verifications, outcome=outcome)

        ns.execute, ns.run = execute, run
        return ns

    return build
