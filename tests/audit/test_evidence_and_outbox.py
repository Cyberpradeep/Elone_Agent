"""Evidence store and transactional outbox."""

import json
import sqlite3

import pytest

from audit import (
    EvidenceConflictError,
    EvidenceTamperedError,
    OutboxRelay,
    store_run_evidence,
)
from contracts.audit import AuditEventTypeEnum
from contracts.execution import Evidence, EvidenceKindEnum

TENANT = "tenant-01"


def _evidence(content=None, evidence_id=None, tenant=TENANT, step=1):
    return Evidence.create(issue_id="INC-2041", tenant_id=tenant, step_number=step, kind=EvidenceKindEnum.TOOL_OUTPUT,
                           content=content or {"status": "RUNNING"}, evidence_id=evidence_id)


# --- evidence store ---


def test_put_and_get_round_trip(stores):
    ev = _evidence()
    stores.evidence.put(ev)
    assert stores.evidence.get(ev.evidence_id, TENANT) == ev


def test_put_is_idempotent_but_refuses_different_content(stores):
    ev = _evidence(evidence_id="EVD-0123456789ab")
    stores.evidence.put(ev)
    stores.evidence.put(ev)
    assert len(stores.evidence.for_issue(TENANT, "INC-2041")) == 1
    with pytest.raises(EvidenceConflictError):
        stores.evidence.put(_evidence(content={"status": "STOPPED"}, evidence_id="EVD-0123456789ab"))


def test_evidence_is_tenant_scoped(stores):
    ev = _evidence()
    stores.evidence.put(ev)
    assert stores.evidence.get(ev.evidence_id, "tenant-02") is None
    assert stores.evidence.missing("tenant-02", [ev.evidence_id]) == [ev.evidence_id]


@pytest.mark.parametrize("sql", ["UPDATE evidence SET content = '{}'", "DELETE FROM evidence"])
def test_evidence_is_append_only(stores, sql):
    stores.evidence.put(_evidence())
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        stores.db.query(sql)


def test_tampered_evidence_is_detected_on_read(stores):
    ev = _evidence()
    stores.evidence.put(ev)
    stores.db.query("DROP TRIGGER evidence_no_update")
    stores.db.query("UPDATE evidence SET content = ?", (json.dumps({"status": "STOPPED"}),))
    with pytest.raises(EvidenceTamperedError):
        stores.evidence.get(ev.evidence_id, TENANT)


def test_missing_reports_unstored_ids_in_order(stores):
    stored = _evidence()
    stores.evidence.put(stored)
    assert stores.evidence.missing(TENANT, ["EVD-aaaaaaaaaaaa", stored.evidence_id, "EVD-bbbbbbbbbbbb"]) == [
        "EVD-aaaaaaaaaaaa", "EVD-bbbbbbbbbbbb"]
    assert stores.evidence.missing(TENANT, []) == []


def test_for_issue_orders_by_step(stores):
    stores.evidence.put_many([_evidence(step=2), _evidence(step=1)])
    assert [e.step_number for e in stores.evidence.for_issue(TENANT, "INC-2041")] == [1, 2]


def test_store_run_evidence_from_pipeline(pipeline):
    from tests.audit.conftest import L1, make_plan

    plan = make_plan("INC-2041", "SOP-WIN-014",
                     ("Check spooler", "winrm_jea", "get_service", {"name": "Spooler", "target_host": "PRN-SRV-01"}, L1))
    run = pipeline.run(plan)
    ids = [e.evidence_id for r in run.results for e in r.evidence]
    assert ids and pipeline.stores.evidence.missing("tenant-northwind", ids) == []
    assert store_run_evidence(pipeline.stores.evidence, run.results, run.verifications) == len(ids)  # Re-store is a no-op


# --- outbox ---


def _events(stores, n):
    return [stores.audit.record(AuditEventTypeEnum.STEP_STARTED, "INC-2041", TENANT, "a5_executor", {"n": i})
            for i in range(n)]


def test_relay_delivers_in_order_and_marks_published(stores):
    events = _events(stores, 3)
    delivered = []
    stats = OutboxRelay(stores.db, delivered.append).relay_once()
    assert stats.published == 3
    assert [m["event_id"] for m in delivered] == [e.event_id for e in events]
    assert OutboxRelay(stores.db, delivered.append).counts() == {"PUBLISHED": 3}


def test_failed_delivery_stops_batch_and_retries_later(stores):
    _events(stores, 3)
    delivered, fail = [], {"on": True}

    def publish(message):
        if fail["on"] and message["payload"]["n"] == 1:
            raise ConnectionError("stream down")
        delivered.append(message["payload"]["n"])

    relay = OutboxRelay(stores.db, publish)
    assert relay.relay_once().failed == 1
    assert delivered == [0]  # Message 2 waits behind message 1 to keep order
    fail["on"] = False
    relay.relay_once()
    assert delivered == [0, 1, 2]


def test_message_goes_dead_after_max_attempts_and_queue_moves_on(stores):
    _events(stores, 2)
    delivered = []

    def publish(message):
        if message["payload"]["n"] == 0:
            raise ValueError("poison message")
        delivered.append(message["payload"]["n"])

    relay = OutboxRelay(stores.db, publish, max_attempts=3)
    relay.relay_once()
    relay.relay_once()
    stats = relay.relay_once()
    assert stats.dead == 1 and stats.published == 1
    assert delivered == [1]
    assert relay.counts() == {"DEAD": 1, "PUBLISHED": 1}


def test_outbox_rows_cannot_be_deleted_or_rewritten(stores):
    _events(stores, 1)
    with pytest.raises(sqlite3.DatabaseError):
        stores.db.query("DELETE FROM outbox")
    with pytest.raises(sqlite3.DatabaseError):
        stores.db.query("UPDATE outbox SET message = '{}'")
