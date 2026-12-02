"""End to end: executor -> durable audit -> outbox -> bus -> SSE and agent monitor."""

from fastapi.testclient import TestClient

from agents.a3_discovery import InMemoryLockManager, ToolDiscovery, synthetic_pilot_cmdb
from agents.a5_execution import StepContext, StepExecutor
from api import create_api_app
from api.auth import AuthenticatedUser, create_access_token
from audit import AuditDatabase, OutboxRelay, SqliteAuditStore
from contracts.audit import AuditEvent
from contracts.events import EventStatusEnum
from contracts.plan import ExecutionPlan, ExecutionStep
from contracts.policy import RiskLevelEnum
from contracts.sop import SOPReference
from events import EventBus, TelemetryCollector
from events.sse import get_event_bus
from orchestrator.kill_switch import KillSwitch
from tools.adapters.mock import MockFaultEnum, build_mock_registry

TENANT = "tenant-northwind"


def _plan():
    sop = SOPReference(sop_id="SOP-BKP-003", version="1.0.0", canonical_hash="a" * 64, title="Backup",
                       tenant_id=TENANT)
    step = ExecutionStep(step_number=1, title="Start backup", tool_name="backup_api", operation="run_backup",
                         parameters={"policy": "FullDaily"}, risk_level=RiskLevelEnum.LEVEL_3_HIGH_MUTATION)
    return ExecutionPlan.create(issue_id="INC-2045", sop=sop, steps=[step])


def test_inc_2045_events_reach_the_live_terminal_and_agent_monitor():
    db = AuditDatabase()
    store = SqliteAuditStore(db)
    registry, adapters = build_mock_registry()
    adapters["backup_api"].queue_fault("run_backup", MockFaultEnum.ERROR, times=4, error_code="BACKUP_JOB_FAILED")
    locks = InMemoryLockManager()
    executor = StepExecutor(registry, locks, store, kill_switch=KillSwitch(), sleep=lambda s: None)
    discovery = ToolDiscovery(registry, synthetic_pilot_cmdb(TENANT), locks)
    plan = _plan()
    report = discovery.discover(plan, TENANT)
    lease = discovery.acquire_locks(report, "run-1")[0]
    executor.execute_step(StepContext(issue_id="INC-2045", tenant_id=TENANT, plan_hash=plan.plan_hash,
                                      run_id="run-1", step=plan.steps[0], discovery=report.steps[0], lease=lease))

    bus, collector = EventBus(), TelemetryCollector()

    def publish(message):
        bus.publish_outbox_message(message)
        collector.ingest_audit_event(AuditEvent.model_validate(message))

    stats = OutboxRelay(db, publish).relay_once()
    assert stats.published == len(store.events(TENANT, "INC-2045"))
    OutboxRelay(db, publish).relay_once()  # Nothing left; no duplicates

    # Agent monitor numbers come from the real events: 4 calls, 3 retries
    monitor = collector.get(TENANT, "INC-2045", "a5_executor")
    assert (monitor.tool_calls, monitor.retries, monitor.last_error) == (4, 3, "BACKUP_JOB_FAILED")

    # Live terminal over SSE
    app = create_api_app()
    app.dependency_overrides[get_event_bus] = lambda: bus
    token = create_access_token(AuthenticatedUser(user_id="operator.one", tenant_id=TENANT, roles=["operator"]))
    body = TestClient(app).get("/api/v1/events/stream?follow=false&issue_id=INC-2045",
                               headers={"Authorization": f"Bearer {token}"}).text
    lines = [line[6:] for line in body.splitlines() if line.startswith("data: ")]
    assert len(lines) == stats.published
    import json
    events = [json.loads(l) for l in lines]
    results = [e for e in events if e["event_type"] == "TOOL_INVOKED" and e["message"].startswith("backup_api.run_backup ->")]
    assert [e["retry"] for e in results] == [0, 1, 2, 3]
    assert all(e["status"] == EventStatusEnum.FAILED.value and e["evidence_id"] for e in results)
    assert events[-1]["event_type"] == "STEP_FINISHED" and events[-1]["status"] == "FAILED"
    assert "RETRIES_EXHAUSTED" in events[-1]["message"]
