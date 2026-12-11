"""CI benchmark for concurrent plan-ready latency using the durable SQLite stores."""

import concurrent.futures
from collections import Counter
import json
import math
import platform
import sqlite3
import sys
import threading

from agents.a3_discovery.locks_sqlite import SqliteLockManager
from api.console_services import IssueBoard
from audit import AuditDatabase, SqliteAuditStore
from contracts.audit import AuditEventTypeEnum
from contracts.state import EngineStateEnum
from orchestrator.kill_switch import KillSwitch
from orchestrator.lifecycle import PauseController
from orchestrator.runtime import EngineRuntime
from tools.adapters.mock import build_mock_registry


TENANT = "tenant-northwind"
CONCURRENT_RUNS = 20
PLAN_READY_LIMIT_SECONDS = 15.0
REQUIRED_EVENT_TYPES = {
    AuditEventTypeEnum.ISSUE_RECEIVED,
    AuditEventTypeEnum.PLAN_GENERATED,
    AuditEventTypeEnum.POLICY_EVALUATED,
    AuditEventTypeEnum.APPROVAL_REQUESTED,
}


def test_twenty_concurrent_runs_meet_plan_ready_slo_and_preserve_events(tmp_path, request):
    audit_db = AuditDatabase(str(tmp_path / "engine_audit.sqlite"))
    request.addfinalizer(audit_db.close)
    audit_store = SqliteAuditStore(audit_db)
    lock_manager = SqliteLockManager(db_path=str(tmp_path / "resource_locks.sqlite"), create=True)
    registry, _ = build_mock_registry(hang_seconds=0.01)
    runtime = EngineRuntime(
        registry=registry,
        db=audit_db,
        audit_store=audit_store,
        locks=lock_manager,
        issues=IssueBoard(),
        kill_switch=KillSwitch(),
        pause_controller=PauseController(),
    )
    barrier = threading.Barrier(CONCURRENT_RUNS)

    def start_run(index):
        barrier.wait(timeout=30)
        issue_id = f"INC-{9800 + index}"
        result = runtime.start_run(
            issue_id=issue_id,
            tenant_id=TENANT,
            raw_text="Print spooler stuck on PRN-SRV-01.",
        )
        return issue_id, result.workflow_state

    with concurrent.futures.ThreadPoolExecutor(max_workers=CONCURRENT_RUNS) as pool:
        results = list(pool.map(start_run, range(1, CONCURRENT_RUNS + 1), timeout=60))

    latencies_seconds = []
    all_event_ids = []
    for issue_id, workflow_state in results:
        assert workflow_state == EngineStateEnum.AWAITING_APPROVAL
        events = audit_store.events(TENANT, issue_id)
        event_counts = Counter(event.event_type for event in events)
        assert REQUIRED_EVENT_TYPES.issubset(event_counts)
        assert event_counts[AuditEventTypeEnum.ISSUE_RECEIVED] == 1
        assert event_counts[AuditEventTypeEnum.PLAN_GENERATED] == 1
        assert event_counts[AuditEventTypeEnum.POLICY_EVALUATED] == 1
        assert event_counts[AuditEventTypeEnum.APPROVAL_REQUESTED] == 1
        discovery_events = [
            event for event in events
            if event.event_type == AuditEventTypeEnum.TOOL_INVOKED
            and event.payload.get("phase") == "discovery"
        ]
        assert len(discovery_events) == 1
        assert discovery_events[0].payload["steps_ready"] == discovery_events[0].payload["steps_total"]
        assert discovery_events[0].payload["blocked_reasons"] == []
        assert [event.sequence_number for event in events] == list(range(1, len(events) + 1))
        assert audit_store.verify_chain(TENANT, issue_id).valid

        received = next(event for event in events if event.event_type == AuditEventTypeEnum.ISSUE_RECEIVED)
        plan_ready = next(event for event in events if event.event_type == AuditEventTypeEnum.PLAN_GENERATED)
        assert plan_ready.timestamp >= received.timestamp
        latencies_seconds.append((plan_ready.timestamp - received.timestamp).total_seconds())
        all_event_ids.extend(event.event_id for event in events)

    assert len(all_event_ids) == len(set(all_event_ids))
    sorted_latencies = sorted(latencies_seconds)
    p95_seconds = sorted_latencies[math.ceil(0.95 * CONCURRENT_RUNS) - 1]
    benchmark = {
        "runs": CONCURRENT_RUNS,
        "workers": CONCURRENT_RUNS,
        "plan_ready_latency_seconds": {
            "p95_nearest_rank": round(p95_seconds, 6),
            "max": round(max(sorted_latencies), 6),
        },
        "slo_seconds": PLAN_READY_LIMIT_SECONDS,
        "environment": {
            "os": f"{platform.system()} {platform.release()}",
            "python": sys.version.split()[0],
            "sqlite": sqlite3.sqlite_version,
            "audit_store": "SQLite WAL, synchronous FULL",
            "lock_store": "SQLite",
        },
    }
    print("PLAN_READY_BENCHMARK=" + json.dumps(benchmark, sort_keys=True))
    assert p95_seconds <= PLAN_READY_LIMIT_SECONDS, (
        f"20-run plan-ready p95 was {p95_seconds:.3f}s; limit is {PLAN_READY_LIMIT_SECONDS:.1f}s"
    )
