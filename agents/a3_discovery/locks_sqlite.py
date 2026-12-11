"""Durable resource locks backed by SQLite (A3, edge case 20, multi-process).

InMemoryLockManager only protects one engine process. This manager keeps the
same leases, TTLs and fencing tokens in a SQLite file, so several worker
processes on one host share one view of who holds which resource.

Design choices, and why:
- Every write runs inside BEGIN IMMEDIATE, which takes SQLite's write lock up
  front, so the read-check-write of an acquire is atomic across processes.
- One row per resource keeps last_token even after release, so fencing tokens
  only ever go up, including across restarts.
- acquire_all takes every key in one transaction: on any conflict or error the
  transaction rolls back and nothing stays locked, with no compensating release.
- Each thread keeps one connection and commits before returning, so the write
  lock does not outlive a call and connections are never shared across threads.
  Opening a new file handle on every acquire was slow enough to miss the
  100-cycle budget on Windows.
- Every call is bounded: the busy timeout limits waiting for another writer and
  a progress-handler deadline interrupts a statement that runs too long.
- Fail closed: a missing database, missing schema, locked database or bad row
  raises LockStoreError. It never reports a resource as free.

The database must be created on purpose (create=True, or initialize_lock_db) so
a mistyped path fails instead of silently starting an empty lock table.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable, Iterator, List, Optional, Tuple

from contracts.discovery import ResourceLease
from agents.a3_discovery.locks import (
    DEFAULT_TTL_SECONDS,
    MAX_TTL_SECONDS,
    LockConflictError,
    LockError,
    StaleLeaseError,
)

logger = logging.getLogger(__name__)

ENV_DB_PATH = "ELONE_LOCK_DB_PATH"
ENV_DB_TIMEOUT = "ELONE_LOCK_DB_TIMEOUT_SECONDS"
DEFAULT_DB_TIMEOUT_SECONDS = 5.0
_PROGRESS_STEPS = 1000  # SQLite VM steps between deadline checks

_SCHEMA = """
CREATE TABLE IF NOT EXISTS resource_locks (
    resource_key  TEXT PRIMARY KEY,
    last_token    INTEGER NOT NULL CHECK (last_token >= 1),
    lease_id      TEXT,
    owner         TEXT,
    acquired_at   TEXT,
    expires_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_resource_locks_owner ON resource_locks(owner);
"""

_SELECT = ("SELECT resource_key, last_token, lease_id, owner, acquired_at, expires_at "
           "FROM resource_locks WHERE resource_key = ?")

_Row = Tuple[str, int, Optional[str], Optional[str], Optional[str], Optional[str]]


class LockStoreError(LockError):
    """The lock database is missing, locked, misconfigured or corrupt. Callers must stop."""

    def __init__(self, message: str):
        super().__init__("LOCK_STORE_UNAVAILABLE", message)


def _resolve_db_path(db_path: Optional[str]) -> Path:
    """Explicit argument first, then the environment. No built-in default path."""
    raw = db_path if db_path is not None else os.environ.get(ENV_DB_PATH, "")
    if not str(raw).strip():
        raise LockStoreError(f"No lock database configured; pass db_path or set {ENV_DB_PATH}")
    return Path(raw)


def _resolve_timeout(timeout_seconds: Optional[float]) -> float:
    """Explicit argument first, then the environment, then the default. Must be positive."""
    if timeout_seconds is None:
        raw = os.environ.get(ENV_DB_TIMEOUT)
        if raw is None or not raw.strip():
            return DEFAULT_DB_TIMEOUT_SECONDS
        try:
            timeout_seconds = float(raw)
        except ValueError as exc:
            raise LockStoreError(f"{ENV_DB_TIMEOUT} must be a number of seconds") from exc
    if not 0 < timeout_seconds <= 300:
        raise LockStoreError("Lock database timeout must be between 0 and 300 seconds")
    return float(timeout_seconds)


def initialize_lock_db(db_path: str) -> None:
    """Create the lock database and schema. Safe to call again on an existing database."""
    path = Path(db_path)
    if not path.parent.exists():
        raise LockStoreError("Parent directory of the lock database does not exist")
    try:
        conn = sqlite3.connect(str(path), timeout=DEFAULT_DB_TIMEOUT_SECONDS, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.error("Lock database initialisation failed: %s", type(exc).__name__)
        raise LockStoreError(f"Could not initialise lock database: {type(exc).__name__}") from exc


class SqliteLockManager:
    """Process-safe lease locks with monotonic fencing tokens, stored in SQLite.

    Same public methods, errors and ResourceLease results as InMemoryLockManager.
    Store failures raise LockStoreError (a LockError).
    """

    def __init__(self, db_path: Optional[str] = None, clock: Callable[[], datetime] = datetime.utcnow,
                 max_ttl_seconds: int = MAX_TTL_SECONDS, timeout_seconds: Optional[float] = None,
                 create: bool = False):
        self._path = _resolve_db_path(db_path)
        self._timeout = _resolve_timeout(timeout_seconds)
        self._clock = clock
        self._max_ttl = max_ttl_seconds
        self._local = threading.local()
        if create:
            initialize_lock_db(str(self._path))
        elif not self._path.is_file():
            raise LockStoreError("Lock database file does not exist; create it with create=True")
        with self._txn(write=False) as conn:  # Fail fast on a wrong or empty database
            conn.execute("SELECT 1 FROM resource_locks LIMIT 1").fetchall()

    # -- connection handling -------------------------------------------------

    def close(self) -> None:
        """Drop this thread's connection so the file can be removed or reopened."""
        conn = getattr(self._local, "conn", None)
        self._local.conn = None
        if conn is None:
            return
        try:
            conn.close()
        except sqlite3.Error:
            logger.exception("Lock database connection close failed")

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            return

    def _connect(self) -> sqlite3.Connection:
        """Reuse this thread's connection. mode=rw never creates a missing file."""
        if not self._path.is_file():
            self.close()
            raise sqlite3.OperationalError("unable to open database file")
        cached = getattr(self._local, "conn", None)
        if cached is not None:
            return cached
        uri = f"{self._path.resolve().as_uri()}?mode=rw"
        conn = sqlite3.connect(uri, uri=True, timeout=self._timeout, isolation_level=None)
        conn.execute("PRAGMA synchronous=FULL")  # A lost commit could let a token go backwards
        self._local.conn = conn
        return conn

    @contextmanager
    def _txn(self, write: bool) -> Iterator[sqlite3.Connection]:
        """One bounded transaction on a fresh connection; rolled back and closed on any error."""
        try:
            conn = self._connect()
        except sqlite3.Error as exc:
            logger.error("Lock database connect failed: %s", type(exc).__name__)
            raise LockStoreError(f"Lock database unavailable: {type(exc).__name__}: {exc}") from exc
        deadline = time.monotonic() + self._timeout
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, _PROGRESS_STEPS)
        try:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            self._rollback(conn)
            self.close()
            logger.error("Lock database operation failed: %s", type(exc).__name__)
            raise LockStoreError(f"Lock database operation failed: {type(exc).__name__}: {exc}") from exc
        except BaseException:
            self._rollback(conn)
            self.close()
            raise
        finally:
            live = getattr(self._local, "conn", None)
            if live is not None:
                try:
                    live.set_progress_handler(None, 0)
                except sqlite3.Error:
                    self.close()

    @staticmethod
    def _rollback(conn: sqlite3.Connection) -> None:
        """Roll back if a transaction is open. Closing the connection also discards it."""
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                logger.exception("Lock database rollback failed; connection close will discard the transaction")

    # -- row helpers ---------------------------------------------------------

    def _ttl(self, ttl_seconds: int) -> timedelta:
        if not 1 <= ttl_seconds <= self._max_ttl:
            raise ValueError(f"Lease TTL must be between 1 and {self._max_ttl} seconds")
        return timedelta(seconds=ttl_seconds)

    @staticmethod
    def _row_lease(row: Optional[_Row]) -> Optional[ResourceLease]:
        """The lease stored in a row, or None if the row holds no lease."""
        if row is None or row[2] is None:
            return None
        try:
            return ResourceLease(lease_id=row[2], resource_key=row[0], owner=row[3], fencing_token=row[1],
                                 acquired_at=datetime.fromisoformat(row[4]),
                                 expires_at=datetime.fromisoformat(row[5]))
        except (TypeError, ValueError) as exc:
            logger.error("Corrupt lock row for a resource: %s", type(exc).__name__)
            raise LockStoreError("Lock database holds a corrupt lease row") from exc

    def _live(self, conn: sqlite3.Connection, resource_key: str, now: datetime
              ) -> Tuple[Optional[_Row], Optional[ResourceLease]]:
        row = conn.execute(_SELECT, (resource_key,)).fetchone()
        lease = self._row_lease(row)
        if lease and lease.expires_at > now:
            return row, lease
        return row, None

    def _acquire_in(self, conn: sqlite3.Connection, resource_key: str, owner: str, ttl: timedelta
                    ) -> ResourceLease:
        """Acquire inside an open write transaction. Same rules as InMemoryLockManager.acquire."""
        now = self._clock()
        row, current = self._live(conn, resource_key, now)
        if current and current.owner != owner:
            raise LockConflictError(resource_key, current.owner, current.expires_at)
        if current:  # Same owner: extend, keep the token
            lease = current.model_copy(update={"expires_at": now + ttl})
            conn.execute("UPDATE resource_locks SET expires_at = ? WHERE resource_key = ?",
                         (lease.expires_at.isoformat(), resource_key))
            return lease
        token = (row[1] if row else 0) + 1
        lease = ResourceLease(lease_id=f"LSE-{uuid.uuid4().hex[:12]}", resource_key=resource_key, owner=owner,
                              fencing_token=token, acquired_at=now, expires_at=now + ttl)
        conn.execute(
            "INSERT INTO resource_locks (resource_key, last_token, lease_id, owner, acquired_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(resource_key) DO UPDATE SET "
            "last_token = excluded.last_token, lease_id = excluded.lease_id, owner = excluded.owner, "
            "acquired_at = excluded.acquired_at, expires_at = excluded.expires_at",
            (resource_key, token, lease.lease_id, owner, now.isoformat(), lease.expires_at.isoformat()),
        )
        return lease

    @staticmethod
    def _check_current(lease: ResourceLease, current: Optional[ResourceLease]) -> None:
        if current is None:
            raise StaleLeaseError(f"Lease {lease.lease_id} on '{lease.resource_key}' expired or was released")
        if current.fencing_token != lease.fencing_token or current.owner != lease.owner:
            raise StaleLeaseError(
                f"Lease {lease.lease_id} (token {lease.fencing_token}) was superseded by "
                f"token {current.fencing_token} held by '{current.owner}'"
            )

    # -- public API (mirrors InMemoryLockManager) ----------------------------

    def acquire(self, resource_key: str, owner: str, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> ResourceLease:
        """Take the resource for owner. Re-acquiring by the same owner extends the existing lease."""
        ttl = self._ttl(ttl_seconds)
        with self._txn(write=True) as conn:
            return self._acquire_in(conn, resource_key, owner, ttl)

    def acquire_all(self, resource_keys: Iterable[str], owner: str, ttl_seconds: int = DEFAULT_TTL_SECONDS
                    ) -> List[ResourceLease]:
        """All-or-nothing in one transaction: any conflict or error leaves nothing locked.

        Keys are taken in sorted order, matching InMemoryLockManager.
        """
        ttl = self._ttl(ttl_seconds)
        keys = sorted(set(resource_keys))
        with self._txn(write=True) as conn:
            return [self._acquire_in(conn, key, owner, ttl) for key in keys]

    def validate(self, lease: ResourceLease) -> None:
        """Raise StaleLeaseError unless this lease is still the live, newest lease on its resource."""
        with self._txn(write=False) as conn:
            _, current = self._live(conn, lease.resource_key, self._clock())
        self._check_current(lease, current)

    def renew(self, lease: ResourceLease, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> ResourceLease:
        """Extend a lease the owner still holds. Check and extend happen in one transaction."""
        ttl = self._ttl(ttl_seconds)
        with self._txn(write=True) as conn:
            now = self._clock()
            _, current = self._live(conn, lease.resource_key, now)
            self._check_current(lease, current)
            renewed = lease.model_copy(update={"expires_at": now + ttl})
            conn.execute("UPDATE resource_locks SET expires_at = ? WHERE resource_key = ?",
                         (renewed.expires_at.isoformat(), lease.resource_key))
            return renewed

    def release(self, lease: ResourceLease) -> bool:
        """Release a lease if it is still the current one. Returns False if it was already gone."""
        with self._txn(write=True) as conn:
            cur = conn.execute(
                "UPDATE resource_locks SET lease_id = NULL, owner = NULL, acquired_at = NULL, expires_at = NULL "
                "WHERE resource_key = ? AND owner = ? AND last_token = ? AND lease_id IS NOT NULL",
                (lease.resource_key, lease.owner, lease.fencing_token),
            )
            return cur.rowcount == 1

    def release_all(self, owner: str) -> int:
        """Release every lease held by a run (cancel, kill switch, completion)."""
        with self._txn(write=True) as conn:
            cur = conn.execute(
                "UPDATE resource_locks SET lease_id = NULL, owner = NULL, acquired_at = NULL, expires_at = NULL "
                "WHERE owner = ? AND lease_id IS NOT NULL",
                (owner,),
            )
            return cur.rowcount

    def holder(self, resource_key: str) -> Optional[ResourceLease]:
        with self._txn(write=False) as conn:
            return self._live(conn, resource_key, self._clock())[1]
