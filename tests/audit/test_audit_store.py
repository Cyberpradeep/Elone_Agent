"""Append-only hash-chained audit store."""

import json
import sqlite3
import threading

import pytest

from audit import AuditDatabase, AuditUnavailableError, SqliteAuditStore
from contracts.audit import GENESIS_HASH, AuditEventTypeEnum
from contracts.execution import REDACTED

T = AuditEventTypeEnum
TENANT = "tenant-01"


def _record(store, issue="INC-2041", tenant=TENANT, event=T.STEP_STARTED, payload=None):
    return store.record(event, issue, tenant, "a5_executor", payload or {"step_number": 1})


def test_events_form_a_chain_per_run(stores):
    first = _record(stores.audit)
    second = _record(stores.audit, event=T.TOOL_INVOKED)
    other_run = _record(stores.audit, issue="INC-2042")
    assert (first.sequence_number, second.sequence_number, other_run.sequence_number) == (1, 2, 1)
    assert first.previous_event_hash == GENESIS_HASH
    assert second.previous_event_hash == first.event_hash
    assert other_run.previous_event_hash == GENESIS_HASH


def test_stored_events_read_back_identically(stores):
    written = [_record(stores.audit, payload={"step_number": n, "nested": {"a": [1, 2]}}) for n in (1, 2, 3)]
    assert stores.audit.events(TENANT, "INC-2041") == written


def test_chain_verifies(stores):
    for _ in range(5):
        _record(stores.audit)
    check = stores.audit.verify_chain(TENANT, "INC-2041")
    assert check.valid and check.events_checked == 5
    assert check.head_hash == stores.audit.head_hash(TENANT, "INC-2041")


def test_empty_chain_is_valid(stores):
    check = stores.audit.verify_chain(TENANT, "INC-9999")
    assert check.valid and check.events_checked == 0 and check.head_hash is None


@pytest.mark.parametrize("sql", ["UPDATE audit_events SET actor = 'attacker'",
                                 "DELETE FROM audit_events"])
def test_database_refuses_changes_to_audit_events(stores, sql):
    _record(stores.audit)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        stores.db.query(sql)
    assert len(stores.audit.events(TENANT, "INC-2041")) == 1


def _bypass_triggers(db):
    """Simulate an attacker with direct file access who drops the protection triggers."""
    db.query("DROP TRIGGER audit_events_no_update")
    db.query("DROP TRIGGER audit_events_no_delete")


def test_tampered_payload_is_detected_at_the_exact_event(stores):
    for n in range(1, 5):
        _record(stores.audit, payload={"step_number": n})
    _bypass_triggers(stores.db)
    stores.db.query("UPDATE audit_events SET payload = ? WHERE sequence_number = 3",
                    (json.dumps({"step_number": 99}),))
    check = stores.audit.verify_chain(TENANT, "INC-2041")
    assert not check.valid and check.first_bad_sequence == 3
    assert "does not match its hash" in check.reason


def test_deleted_middle_event_is_detected(stores):
    for _ in range(4):
        _record(stores.audit)
    _bypass_triggers(stores.db)
    stores.db.query("DELETE FROM audit_events WHERE sequence_number = 2")
    check = stores.audit.verify_chain(TENANT, "INC-2041")
    assert not check.valid and check.first_bad_sequence == 2


def test_truncated_tail_is_detected_with_anchored_head(stores):
    for _ in range(3):
        _record(stores.audit)
    anchored = stores.audit.head_hash(TENANT, "INC-2041")
    _bypass_triggers(stores.db)
    stores.db.query("DELETE FROM audit_events WHERE sequence_number = 3")
    assert stores.audit.verify_chain(TENANT, "INC-2041").valid  # Undetectable without an anchor...
    check = stores.audit.verify_chain(TENANT, "INC-2041", expected_head=anchored)
    assert not check.valid and "anchored head" in check.reason  # ...detected with one


def test_runs_are_tenant_isolated(stores):
    _record(stores.audit, tenant="tenant-01")
    _record(stores.audit, tenant="tenant-02")
    assert len(stores.audit.events("tenant-01", "INC-2041")) == 1
    assert stores.audit.events("tenant-03", "INC-2041") == []


def test_secrets_are_redacted_before_storage(stores):
    event = _record(stores.audit, payload={"step_number": 1, "password": "P@ss", "log": "token=abc123"})
    assert event.payload["password"] == REDACTED
    assert "abc123" not in event.payload["log"]
    raw = stores.db.query("SELECT payload FROM audit_events")[0][0]
    assert "P@ss" not in raw and "abc123" not in raw


def test_every_event_writes_an_outbox_message_in_the_same_transaction(stores):
    events = [_record(stores.audit) for _ in range(3)]
    rows = stores.db.query("SELECT event_id, status FROM outbox ORDER BY id")
    assert rows == [(e.event_id, "PENDING") for e in events]


def test_failed_write_leaves_neither_event_nor_outbox_message(stores):
    _record(stores.audit)
    stores.db.query("CREATE TRIGGER fail_outbox BEFORE INSERT ON outbox BEGIN SELECT RAISE(ABORT, 'disk'); END;")
    with pytest.raises(AuditUnavailableError):
        _record(stores.audit)
    assert len(stores.audit.events(TENANT, "INC-2041")) == 1
    assert stores.db.query("SELECT COUNT(*) FROM outbox")[0][0] == 1


def test_unreachable_database_raises_audit_unavailable(stores):
    stores.db.close()
    with pytest.raises(AuditUnavailableError):
        _record(stores.audit)
    assert stores.db.health_check() is False


def test_chain_survives_restart(tmp_path):
    path = str(tmp_path / "audit.db")
    first_db = AuditDatabase(path)
    first = _record(SqliteAuditStore(first_db))
    first_db.close()
    store = SqliteAuditStore(AuditDatabase(path))
    second = _record(store)
    assert second.sequence_number == 2 and second.previous_event_hash == first.event_hash
    assert store.verify_chain(TENANT, "INC-2041").valid


def test_concurrent_writers_keep_one_valid_chain(stores):
    barrier = threading.Barrier(8)

    def writer():
        barrier.wait()
        for _ in range(10):
            _record(stores.audit)

    threads = [threading.Thread(target=writer) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check = stores.audit.verify_chain(TENANT, "INC-2041")
    assert check.valid and check.events_checked == 80
