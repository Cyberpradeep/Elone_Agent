"""Shared fixtures for executor tests: mock tools, synthetic CMDB, locks, audit, kill switch."""

from types import SimpleNamespace

import pytest

from agents.a3_discovery import InMemoryLockManager, ToolDiscovery, synthetic_pilot_cmdb
from agents.a5_execution import InMemoryAuditSink, StepContext, StepExecutor
from contracts.plan import ExecutionPlan, ExecutionStep
from contracts.policy import RiskLevelEnum
from contracts.sop import SOPReference
from orchestrator.kill_switch import KillSwitch
from tools.adapters.mock import build_mock_registry

TENANT = "tenant-northwind"
L1, L2, L3 = RiskLevelEnum.LEVEL_1_READONLY, RiskLevelEnum.LEVEL_2_LOW_MUTATION, RiskLevelEnum.LEVEL_3_HIGH_MUTATION


def make_plan(issue_id, *steps, sop_id="SOP-WIN-014"):
    sop = SOPReference(sop_id=sop_id, version="1.0.0", canonical_hash="a" * 64, title="Synthetic SOP",
                       tenant_id=TENANT)
    built = [
        ExecutionStep(step_number=i, title=f"Step {i}", tool_name=t, operation=o, parameters=p, risk_level=r)
        for i, (t, o, p, r) in enumerate(steps, start=1)
    ]
    return ExecutionPlan.create(issue_id=issue_id, sop=sop, steps=built)


SPOOLER = {"name": "Spooler", "target_host": "PRN-SRV-01"}


@pytest.fixture
def env():
    def build(exclude=(), hang=0.3, **executor_kwargs):
        registry, adapters = build_mock_registry(exclude=exclude, hang_seconds=hang)
        locks = InMemoryLockManager()
        audit = InMemoryAuditSink()
        kill_switch = KillSwitch()
        sleeps = []
        executor_kwargs.setdefault("call_timeout_seconds", 0.05)
        executor = StepExecutor(registry, locks, audit, kill_switch=kill_switch, sleep=sleeps.append,
                                rng=lambda: 0.5, **executor_kwargs)
        ns = SimpleNamespace(registry=registry, adapters=adapters, locks=locks, audit=audit,
                             kill_switch=kill_switch, sleeps=sleeps, executor=executor,
                             discovery=ToolDiscovery(registry, synthetic_pilot_cmdb(TENANT), locks))

        def ctx(plan, step_number=1, run_id="run-1", lock=True):
            report = ns.discovery.discover(plan, TENANT)
            sd = report.steps[step_number - 1]
            lease = ns.locks.acquire(sd.resource_key, run_id) if (lock and sd.resource_key and sd.ready) else None
            return StepContext(issue_id=plan.issue_id, tenant_id=TENANT, plan_hash=plan.plan_hash, run_id=run_id,
                               step=plan.steps[step_number - 1], discovery=sd, lease=lease)

        ns.ctx = ctx
        return ns

    return build
