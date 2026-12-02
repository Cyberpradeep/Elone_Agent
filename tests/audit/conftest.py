"""Fixtures: a durable audit database and a full Track B pipeline that writes to it."""

from types import SimpleNamespace

import pytest

from agents.a3_discovery import InMemoryLockManager, ToolDiscovery, synthetic_pilot_cmdb
from agents.a5_execution import StepContext, StepExecutor
from agents.a6_verification import RunSummarizer, StepVerifier, decide_final_status
from audit import AuditDatabase, EvidenceStore, ReportGenerator, SqliteAuditStore, store_run_evidence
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
    built = [ExecutionStep(step_number=i, title=title, tool_name=t, operation=o, parameters=p, risk_level=r)
             for i, (title, t, o, p, r) in enumerate(steps, start=1)]
    return ExecutionPlan.create(issue_id=issue_id, sop=sop, steps=built)


@pytest.fixture
def db():
    database = AuditDatabase(":memory:")
    yield database


@pytest.fixture
def stores(db):
    return SimpleNamespace(db=db, audit=SqliteAuditStore(db), evidence=EvidenceStore(db))


@pytest.fixture
def pipeline(stores):
    registry, adapters = build_mock_registry(hang_seconds=0.3)
    locks, sleeps = InMemoryLockManager(), []
    executor = StepExecutor(registry, locks, stores.audit, kill_switch=KillSwitch(), sleep=sleeps.append,
                            rng=lambda: 0.5, call_timeout_seconds=0.05)
    verifier = StepVerifier(registry, stores.audit, sleep=sleeps.append)
    discovery = ToolDiscovery(registry, synthetic_pilot_cmdb(TENANT), locks)

    def run(plan, run_id="run-1"):
        report = discovery.discover(plan, TENANT)
        leases = {l.resource_key: l for l in discovery.acquire_locks(report, run_id)}
        results = [executor.execute_step(StepContext(issue_id=plan.issue_id, tenant_id=TENANT,
                                                     plan_hash=plan.plan_hash, run_id=run_id, step=s, discovery=d,
                                                     lease=leases.get(d.resource_key)))
                   for s, d in zip(plan.steps, report.steps)]
        verifications = [verifier.verify(plan, s, r) for s, r in zip(plan.steps, results)]
        store_run_evidence(stores.evidence, results, verifications)
        outcome = decide_final_status(plan.issue_id, TENANT, plan, results, verifications)
        summary = RunSummarizer(None).summarize(outcome, plan, results, verifications)
        return SimpleNamespace(plan=plan, results=results, verifications=verifications, outcome=outcome,
                               summary=summary)

    return SimpleNamespace(run=run, adapters=adapters, executor=executor, stores=stores,
                           reports=ReportGenerator(stores.audit, stores.evidence))
