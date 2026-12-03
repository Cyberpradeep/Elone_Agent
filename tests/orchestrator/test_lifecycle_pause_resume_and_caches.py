"""Tests for PR-16B: Operator Pause/Resume, Knowledge/Plan Cache Wiring, Rollback Propagation & LLM Circuit Breaker."""

import json
import pytest

from agents.a1_understanding.intake import intake_ticket
from agents.a2_planning.planner import DeterministicPlanner
from agents.a4_policy import (
    LLMAdvisoryCircuitBreaker,
    PolicyEngine,
    SafeLLMAdvisoryClient,
)
from cache.caches import KnowledgeCache, PlanCache
from contracts.issue import Issue, IssuePriorityEnum, IssueSourceEnum
from contracts.plan import ExecutionPlan, ExecutionStep
from contracts.policy import EnvironmentEnum, RiskLevelEnum
from contracts.sop import SOPReference
from contracts.state import EngineStateEnum
from hub_client.mock_hub import MockHubService
from orchestrator.checkpointer import SqliteCheckpointer
from orchestrator.lifecycle import GLOBAL_PAUSE_CONTROLLER, pause_execution, resume_execution
from orchestrator.state_graph import ExecutionModeEnum, create_orchestrator_graph
from orchestrator.stubs import MockExecutorWorker, MockVerifierWorker


@pytest.fixture(autouse=True)
def clean_pause_state():
    GLOBAL_PAUSE_CONTROLLER.resume("INC-3001")
    yield
    GLOBAL_PAUSE_CONTROLLER.resume("INC-3001")


def test_operator_pause_and_resume_at_step_boundary():
    """Operator pause holds run cleanly in SQLite before execution, and resume completes it."""
    cp = SqliteCheckpointer(":memory:")
    executor = MockExecutorWorker()
    verifier = MockVerifierWorker()
    graph = create_orchestrator_graph(
        checkpointer=cp,
        interrupt_on_approval=False,
        interrupt_on_pause=True,
        executor=executor,
        verifier=verifier,
    )

    sop = SOPReference(
        sop_id="SOP-WIN-014",
        version="1.0.0",
        canonical_hash="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        title="Windows Print Spooler Service Recovery",
        tenant_id="tenant-northwind",
    )
    step = ExecutionStep(
        step_number=1,
        title="Check Spooler",
        tool_name="winrm_jea",
        operation="get_service",
        parameters={"name": "Spooler"},
        risk_level=RiskLevelEnum.LEVEL_1_READONLY,
    )
    plan = ExecutionPlan.create(issue_id="INC-3001", sop=sop, steps=[step]).model_dump(mode="json")

    config = {"configurable": {"thread_id": "thread-pause-3001"}}
    pause_execution("INC-3001")

    graph.invoke(
        {
            "workflow_state": EngineStateEnum.RECEIVED.value,
            "mode": ExecutionModeEnum.SUPERVISED.value,
            "issue_id": "INC-3001",
            "environment": EnvironmentEnum.DEV.value,
            "issue": {"title": "Spooler Check", "description": "Read-only check"},
            "plan": plan,
        },
        config=config,
    )

    snap = graph.get_state(config)
    assert "pause" in snap.next
    assert len(executor.invocations) == 0

    resumed = resume_execution("INC-3001", graph=graph, config=config)
    assert resumed["resumed"] is True
    assert resumed["state"]["workflow_state"] == EngineStateEnum.COMPLETED.value
    assert len(executor.invocations) == 1
    cp.close()


def test_a1_intake_wires_knowledge_cache():
    """intake_ticket fetches from hub_client on miss, populates KnowledgeCache, and hits on repeat."""
    hub = MockHubService()
    knowledge_cache = KnowledgeCache(ttl_seconds=300)
    calls = 0

    class _HubProxy:
        def list_published_sops(self, tenant_id: str):
            nonlocal calls
            calls += 1
            return [item["ref"] for item in hub._sops.values() if item["ref"].tenant_id == tenant_id]

    proxy = _HubProxy()
    first = intake_ticket(
        raw_text="Windows Print Spooler crashed on server",
        tenant_id="tenant-northwind",
        issue_id="INC-3010",
        knowledge_cache=knowledge_cache,
        hub_client=proxy,
    )
    assert first.catalog_cache_hit is False
    assert first.matched_sop.sop_id == "SOP-WIN-014"
    assert calls == 1

    second = intake_ticket(
        raw_text="Windows Print Spooler crashed again",
        tenant_id="tenant-northwind",
        issue_id="INC-3011",
        knowledge_cache=knowledge_cache,
        hub_client=proxy,
    )
    assert second.catalog_cache_hit is True
    assert second.matched_sop.sop_id == "SOP-WIN-014"
    assert calls == 1


def test_a2_planner_wires_plan_cache_and_preserves_rollback():
    """DeterministicPlanner populates PlanCache, preserves rollback_step, and hits cache on matching inputs."""
    hub = MockHubService()
    signed_sop = hub.get_sop_version("SOP-WIN-014", "1.0.0")
    signed_sop.body_json["steps"][0]["rollback_step"] = {"operation": "noop_diagnostic"}

    plan_cache = PlanCache(ttl_seconds=3600)
    planner = DeterministicPlanner(plan_cache=plan_cache)

    issue1 = Issue(
        issue_id="INC-3020",
        tenant_id="tenant-northwind",
        source=IssueSourceEnum.MANUAL,
        raw_text="Windows Print Spooler failed",
        customer_email="pradeep@northwind.com",
        priority=IssuePriorityEnum.P2_HIGH,
        entities={"hostname": "PRN-SRV-01"},
    )
    plan1 = planner.build_plan(issue1, signed_sop)
    assert planner.last_cache_hit is False
    assert plan1.steps[0].rollback_step == {"operation": "noop_diagnostic"}

    issue2 = Issue(
        issue_id="INC-3021",
        tenant_id="tenant-northwind",
        source=IssueSourceEnum.MANUAL,
        raw_text="Windows Print Spooler failed on same host",
        customer_email="pradeep@northwind.com",
        priority=IssuePriorityEnum.P2_HIGH,
        entities={"hostname": "PRN-SRV-01"},
    )
    plan2 = planner.build_plan(issue2, signed_sop)
    assert planner.last_cache_hit is True
    assert plan2.issue_id == "INC-3021"
    assert plan2.steps[0].rollback_step == {"operation": "noop_diagnostic"}


def test_llm_advisory_invalid_json_and_circuit_breaker_ec10_ec37():
    """Verify EC-10 (malformed JSON fallback) and EC-37 (provider outage circuit breaker)."""
    hub = MockHubService()
    signed_sop = hub.get_sop_version("SOP-WIN-014", "1.0.0")
    issue = Issue(
        issue_id="INC-3030",
        tenant_id="tenant-northwind",
        source=IssueSourceEnum.MANUAL,
        raw_text="Windows Print Spooler failed",
        customer_email="pradeep@northwind.com",
        priority=IssuePriorityEnum.P2_HIGH,
        entities={"hostname": "PRN-SRV-01"},
    )
    plan = DeterministicPlanner().build_plan(issue, signed_sop)

    # 1. Recorded valid advisory can elevate risk
    client_valid = SafeLLMAdvisoryClient(provider=lambda p: json.dumps({"step_risks": {"1": 3}}))
    res_valid = client_valid.get_advisories(plan)
    assert res_valid.used_fallback is False
    eval_valid = PolicyEngine().evaluate_plan(plan, EnvironmentEnum.DEV, llm_advisories=res_valid.advisories)
    assert eval_valid.step_decisions[0].evaluated_risk == RiskLevelEnum.LEVEL_3_HIGH_MUTATION

    # 2. EC-10: Invalid JSON falls back safely to deterministic rules
    client_bad_json = SafeLLMAdvisoryClient(provider=lambda p: "```json not valid json")
    res_bad = client_bad_json.get_advisories(plan)
    assert res_bad.used_fallback is True
    assert "INVALID_LLM_JSON" in res_bad.fallback_reason

    # 3. EC-37: Provider 503 trips circuit breaker cleanly and recovers after cooldown
    fake_now = [100.0]
    provider_calls = 0

    def _failing_provider(p):
        nonlocal provider_calls
        provider_calls += 1
        raise RuntimeError("HTTP 503 Service Unavailable")

    cb = LLMAdvisoryCircuitBreaker(failure_threshold=2, cooldown_seconds=30.0, clock=lambda: fake_now[0])
    client_down = SafeLLMAdvisoryClient(provider=_failing_provider, circuit_breaker=cb)

    r1 = client_down.get_advisories(plan)
    assert r1.used_fallback is True and r1.circuit_open is False
    r2 = client_down.get_advisories(plan)
    assert r2.used_fallback is True and r2.circuit_open is True
    assert provider_calls == 2

    # Subsequent call while circuit open does NOT invoke failing provider
    r3 = client_down.get_advisories(plan)
    assert r3.fallback_reason == "CIRCUIT_BREAKER_OPEN"
    assert provider_calls == 2

    # Advance clock past cooldown -> resets circuit cleanly
    fake_now[0] += 35.0
    assert cb.is_open() is False
