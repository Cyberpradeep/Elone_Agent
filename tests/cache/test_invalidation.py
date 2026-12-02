"""Cache invalidation from Hub webhooks and audit events, and the cached tool invoker."""

import pytest

from agents.a3_discovery import InMemoryLockManager, ToolDiscovery, synthetic_pilot_cmdb
from agents.a5_execution import InMemoryAuditSink, StepContext, StepExecutor
from cache import CachedToolInvoker, EngineCaches, PlanCache
from contracts.audit import AuditEvent, AuditEventTypeEnum
from contracts.plan import ExecutionPlan, ExecutionStep
from contracts.policy import RiskLevelEnum
from hub_client.mock_hub import MockHubService
from orchestrator.kill_switch import KillSwitch
from tools.adapters.mock import build_mock_registry

TENANT = "tenant-northwind"
SPOOLER = {"name": "Spooler", "target_host": "PRN-SRV-01"}


@pytest.fixture
def caches():
    return EngineCaches()


@pytest.fixture
def sop():
    return MockHubService().get_sop_version("SOP-WIN-014", "1.0.0")


@pytest.mark.parametrize("event", ["sop.deactivated", "sop.superseded", "sop.version_published"])
def test_hub_webhook_drops_sop_and_its_plans(caches, sop, event):
    fp = PlanCache.inputs_fingerprint({})
    caches.knowledge.put_sop(sop)
    caches.knowledge.put_catalog(TENANT, [sop.sop])
    caches.plans.put(sop.sop, fp, [ExecutionStep(step_number=1, title="Step one", tool_name="winrm_jea",
                                                 operation="get_service", parameters=SPOOLER)])
    assert caches.invalidator.on_hub_webhook(TENANT, event, "SOP-WIN-014") == 3
    assert caches.knowledge.get_sop(TENANT, "SOP-WIN-014", "1.0.0", current_hash=sop.canonical_sha256) is None
    assert caches.knowledge.get_catalog(TENANT) is None
    assert caches.plans.get_plan("INC-2041", sop.sop, fp) is None


def test_webhook_for_other_tenant_or_sop_keeps_cache(caches, sop):
    caches.knowledge.put_sop(sop)
    assert caches.invalidator.on_hub_webhook("tenant-other", "sop.deactivated", "SOP-WIN-014") == 0
    assert caches.invalidator.on_hub_webhook(TENANT, "sop.deactivated", "SOP-NET-006") == 0
    assert caches.invalidator.on_hub_webhook(TENANT, "sop.renamed", "SOP-WIN-014") == 0
    assert caches.knowledge.get_sop(TENANT, "SOP-WIN-014", "1.0.0", current_hash=sop.canonical_sha256) is not None


def _result_event(tool, op, params, outcome="SUCCESS"):
    return AuditEvent.create(
        sequence_number=1, event_id="EVT-0123456789ab", event_type=AuditEventTypeEnum.TOOL_INVOKED,
        issue_id="INC-2041", tenant_id=TENANT, actor="a5_executor",
        payload={"phase": "result", "invocation": {"tool_name": tool, "operation": op, "parameters": params,
                                                   "outcome": outcome}},
    )


def _warm_host(caches):
    caches.states.put(TENANT, "PRN-SRV-01", "service/Spooler", {"status": "STOPPED"})
    registry, _ = build_mock_registry()
    caches.tools.put(TENANT, SPOOLER, registry.invoke("winrm_jea", "get_service", SPOOLER))


@pytest.mark.parametrize("outcome", ["SUCCESS", "FAILED", "TIMEOUT_UNKNOWN"])
def test_change_on_host_drops_its_cached_state(caches, outcome):
    _warm_host(caches)
    assert caches.invalidator.on_audit_event(_result_event("winrm_jea", "restart_service", SPOOLER, outcome)) == 2
    assert caches.states.get(TENANT, "PRN-SRV-01", "service/Spooler") is None
    assert caches.tools.get(TENANT, "winrm_jea", "get_service", SPOOLER) is None


def test_reads_and_rejected_calls_keep_cached_state(caches):
    _warm_host(caches)
    assert caches.invalidator.on_audit_event(_result_event("winrm_jea", "get_service", SPOOLER)) == 0
    assert caches.invalidator.on_audit_event(_result_event("winrm_jea", "restart_service", SPOOLER, "REJECTED")) == 0
    other_type = AuditEvent.create(sequence_number=1, event_id="EVT-0123456789ac",
                                   event_type=AuditEventTypeEnum.STEP_STARTED, issue_id="INC-2041",
                                   tenant_id=TENANT, actor="a5_executor", payload={})
    assert caches.invalidator.on_audit_event(other_type) == 0
    assert caches.states.get(TENANT, "PRN-SRV-01", "service/Spooler") is not None


def test_cached_invoker_serves_repeat_reads_without_calling_target(caches):
    registry, adapters = build_mock_registry()
    invoker = CachedToolInvoker(registry, caches.tools, caches.invalidator)
    first, hit1 = invoker.invoke(TENANT, "winrm_jea", "get_service", SPOOLER)
    second, hit2 = invoker.invoke(TENANT, "winrm_jea", "get_service", SPOOLER)
    assert (hit1, hit2) == (False, True) and first == second
    assert len(adapters["winrm_jea"].calls) == 1
    _, hit3 = invoker.invoke(TENANT, "winrm_jea", "get_service", SPOOLER, use_cache=False)
    assert hit3 is False and len(adapters["winrm_jea"].calls) == 2


def test_cached_invoker_never_caches_changes_and_drops_host_after_one(caches):
    registry, adapters = build_mock_registry()
    invoker = CachedToolInvoker(registry, caches.tools, caches.invalidator)
    before, _ = invoker.invoke(TENANT, "winrm_jea", "get_service", SPOOLER)
    assert before.output["status"] == "STOPPED"
    invoker.invoke(TENANT, "winrm_jea", "restart_service", SPOOLER)
    _, hit = invoker.invoke(TENANT, "winrm_jea", "restart_service", SPOOLER)
    assert hit is False  # Changes always go to the target
    after, hit = invoker.invoke(TENANT, "winrm_jea", "get_service", SPOOLER)
    assert hit is False and after.output["status"] == "RUNNING"  # No stale "STOPPED"


def test_cache_is_tenant_isolated_through_invoker(caches):
    registry, adapters = build_mock_registry()
    invoker = CachedToolInvoker(registry, caches.tools, caches.invalidator)
    invoker.invoke("tenant-a", "winrm_jea", "get_service", SPOOLER)
    _, hit = invoker.invoke("tenant-b", "winrm_jea", "get_service", SPOOLER)
    assert hit is False


def test_executor_state_checks_never_use_the_cache(caches):
    """Executor pre-checks read live: a stale 'RUNNING' in the cache must not skip a needed restart."""
    registry, adapters = build_mock_registry()
    caches.states.put(TENANT, "PRN-SRV-01", "service/Spooler", {"status": "RUNNING"})  # Stale, real is STOPPED
    locks = InMemoryLockManager()
    executor = StepExecutor(registry, locks, InMemoryAuditSink(), kill_switch=KillSwitch(), sleep=lambda s: None)
    discovery = ToolDiscovery(registry, synthetic_pilot_cmdb(TENANT), locks)
    sop = MockHubService().get_sop_version("SOP-WIN-014", "1.0.0").sop
    plan = ExecutionPlan.create(issue_id="INC-2041", sop=sop, steps=[ExecutionStep(
        step_number=1, title="Restart spooler", tool_name="winrm_jea", operation="restart_service",
        parameters=SPOOLER, risk_level=RiskLevelEnum.LEVEL_3_HIGH_MUTATION)])
    report = discovery.discover(plan, TENANT)
    lease = discovery.acquire_locks(report, "run-1")[0]
    result = executor.execute_step(StepContext(issue_id="INC-2041", tenant_id=TENANT, plan_hash=plan.plan_hash,
                                               run_id="run-1", step=plan.steps[0], discovery=report.steps[0],
                                               lease=lease))
    assert result.status.value == "SUCCEEDED"
    assert result.output["previous_status"] == "STOPPED"
