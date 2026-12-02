"""Audit Database (B7).

One SQLite database holds the audit log, the evidence store and the outbox.
Writes go through transaction(), so an audit event and its outbox message are
committed together or not at all.

The audit_events and evidence tables are append-only: database triggers
reject every UPDATE and DELETE. The outbox may only have its delivery status
updated, never deleted.

SQLite serves the single-process pilot. A PostgreSQL implementation with the
same schema and the same triggers replaces it before multi-worker runs.
"""

import contextlib
import sqlite3
import threading
from typing import Any, Iterator, List, Sequence

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_events (
    tenant_id           TEXT    NOT NULL,
    issue_id            TEXT    NOT NULL,
    sequence_number     INTEGER NOT NULL,
    event_id            TEXT    NOT NULL UNIQUE,
    event_type          TEXT    NOT NULL,
    actor               TEXT    NOT NULL,
    timestamp           TEXT    NOT NULL,
    payload             TEXT    NOT NULL,
    previous_event_hash TEXT    NOT NULL,
    event_hash          TEXT    NOT NULL,
    PRIMARY KEY (tenant_id, issue_id, sequence_number)
);
CREATE TRIGGER IF NOT EXISTS audit_events_no_update BEFORE UPDATE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_events_no_delete BEFORE DELETE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;

CREATE TABLE IF NOT EXISTS evidence (
    evidence_id    TEXT    PRIMARY KEY,
    tenant_id      TEXT    NOT NULL,
    issue_id       TEXT    NOT NULL,
    step_number    INTEGER NOT NULL,
    invocation_id  TEXT,
    kind           TEXT    NOT NULL,
    content        TEXT    NOT NULL,
    content_sha256 TEXT    NOT NULL,
    truncated      INTEGER NOT NULL,
    captured_at    TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS evidence_by_issue ON evidence (tenant_id, issue_id, step_number);
CREATE TRIGGER IF NOT EXISTS evidence_no_update BEFORE UPDATE ON evidence
BEGIN SELECT RAISE(ABORT, 'evidence is append-only'); END;
CREATE TRIGGER IF NOT EXISTS evidence_no_delete BEFORE DELETE ON evidence
BEGIN SELECT RAISE(ABORT, 'evidence is append-only'); END;

CREATE TABLE IF NOT EXISTS outbox (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id     TEXT    NOT NULL UNIQUE,
    tenant_id    TEXT    NOT NULL,
    issue_id     TEXT    NOT NULL,
    event_type   TEXT    NOT NULL,
    message      TEXT    NOT NULL,
    created_at   TEXT    NOT NULL,
    status       TEXT    NOT NULL DEFAULT 'PENDING',
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_error   TEXT,
    published_at TEXT
);
CREATE INDEX IF NOT EXISTS outbox_pending ON outbox (status, id);
CREATE TRIGGER IF NOT EXISTS outbox_no_delete BEFORE DELETE ON outbox
BEGIN SELECT RAISE(ABORT, 'outbox rows are kept for audit'); END;
CREATE TRIGGER IF NOT EXISTS outbox_message_immutable BEFORE UPDATE OF event_id, message ON outbox
BEGIN SELECT RAISE(ABORT, 'outbox messages are immutable'); END;
"""


class AuditDatabase:
    """Thread-safe SQLite connection with the audit schema installed."""

    def __init__(self, path: str = ":memory:"):
        self.path = path
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._lock = threading.RLock()
        with self._lock:
            if path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=FULL;")  # Audit durability over speed
            self._conn.executescript(SCHEMA)

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run statements atomically. Rolls back and re-raises on any error."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def query(self, sql: str, params: Sequence[Any] = ()) -> List[tuple]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def health_check(self) -> bool:
        try:
            self.query("SELECT 1")
            return True
        except sqlite3.Error:
            return False

    def close(self) -> None:
        with self._lock:
            self._conn.close()
