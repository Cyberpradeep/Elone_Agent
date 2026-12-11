"""Append-Only Hash-Chained Audit Store (B7).

Every event is chained to the previous event of the same run (tenant + issue)
by SHA-256. Changing, removing or reordering any stored event breaks the chain,
and verify_chain() reports the first broken event (the console's Verify chain
button).

"No audit, no action": record() raises AuditUnavailableError when the event
cannot be written, and callers (executor, verifier) must not act without it.
Each event and its outbox message are written in one transaction.

Payloads are redacted before storage as a last line of defence.
"""

import json
import sqlite3
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Protocol, Tuple

from pydantic import BaseModel, ConfigDict

from contracts.audit import GENESIS_HASH, AuditEvent, AuditEventTypeEnum
from contracts.canonical import to_canonical_json
from contracts.tools import DEFAULT_REDACT_FIELDS
from audit.db import AuditDatabase
from tools.adapters.redaction import redact_payload


class AuditUnavailableError(Exception):
    """Raised when an audit event cannot be written. Callers must not act."""


class AuditSink(Protocol):
    def record(self, event_type: AuditEventTypeEnum, issue_id: str, tenant_id: str, actor: str,
               payload: Dict[str, Any]) -> AuditEvent:
        """Write one event or raise AuditUnavailableError."""


class ChainVerification(BaseModel):
    """Result of checking one run's audit chain."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str
    issue_id: str
    valid: bool
    events_checked: int
    head_hash: Optional[str] = None
    first_bad_sequence: Optional[int] = None
    reason: Optional[str] = None


def _row_to_event(row: tuple) -> AuditEvent:
    tenant_id, issue_id, seq, event_id, event_type, actor, ts, payload, prev, ehash = row
    return AuditEvent.model_construct(
        sequence_number=seq,
        event_id=event_id,
        event_type=AuditEventTypeEnum(event_type),
        issue_id=issue_id,
        tenant_id=tenant_id,
        timestamp=datetime.fromisoformat(ts),
        actor=actor,
        payload=json.loads(payload),
        previous_event_hash=prev,
        event_hash=ehash,
    )


EVENT_COLUMNS = ("tenant_id, issue_id, sequence_number, event_id, event_type, actor, timestamp, payload, "
                 "previous_event_hash, event_hash")


class SqliteAuditStore:
    """Durable audit log. Implements the AuditSink interface used by the executor and verifier."""

    def __init__(self, db: AuditDatabase):
        self.db = db

    def record(self, event_type: AuditEventTypeEnum, issue_id: str, tenant_id: str, actor: str,
               payload: Dict[str, Any]) -> AuditEvent:
        safe_payload = redact_payload(payload, DEFAULT_REDACT_FIELDS)
        try:
            with self.db.transaction() as conn:
                last = conn.execute(
                    "SELECT sequence_number, event_hash FROM audit_events WHERE tenant_id = ? AND issue_id = ? "
                    "ORDER BY sequence_number DESC LIMIT 1",
                    (tenant_id, issue_id),
                ).fetchone()
                sequence, previous = (last[0] + 1, last[1]) if last else (1, GENESIS_HASH)
                event = AuditEvent.create(
                    sequence_number=sequence,
                    event_id=f"EVT-{uuid.uuid4().hex[:12]}",
                    event_type=event_type,
                    issue_id=issue_id,
                    tenant_id=tenant_id,
                    actor=actor,
                    payload=safe_payload,
                    previous_event_hash=previous,
                )
                conn.execute(
                    f"INSERT INTO audit_events ({EVENT_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (tenant_id, issue_id, sequence, event.event_id, event.event_type.value, actor,
                     event.timestamp.isoformat(), to_canonical_json(event.payload), previous, event.event_hash),
                )
                conn.execute(
                    "INSERT INTO outbox (event_id, tenant_id, issue_id, event_type, message, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (event.event_id, tenant_id, issue_id, event.event_type.value, event.model_dump_json(),
                     datetime.utcnow().isoformat()),
                )
            return event
        except sqlite3.Error as e:
            raise AuditUnavailableError(f"Audit store write failed ({type(e).__name__})") from e

    def events(self, tenant_id: str, issue_id: str) -> List[AuditEvent]:
        """All events of one run, in order. Tenant-scoped."""
        rows = self.db.query(
            f"SELECT {EVENT_COLUMNS} FROM audit_events WHERE tenant_id = ? AND issue_id = ? ORDER BY sequence_number",
            (tenant_id, issue_id),
        )
        return [_row_to_event(row) for row in rows]

    def issue_histories(self) -> List[Tuple[str, str, List[AuditEvent]]]:
        """Return persisted issue histories for runtime recovery and console rehydration."""
        keys = self.db.query(
            "SELECT tenant_id, issue_id FROM audit_events GROUP BY tenant_id, issue_id ORDER BY tenant_id, issue_id"
        )
        return [(tenant_id, issue_id, self.events(tenant_id, issue_id)) for tenant_id, issue_id in keys]

    def head_hash(self, tenant_id: str, issue_id: str) -> Optional[str]:
        """Hash of the latest event; can be anchored externally to detect truncation."""
        rows = self.db.query(
            "SELECT event_hash FROM audit_events WHERE tenant_id = ? AND issue_id = ? "
            "ORDER BY sequence_number DESC LIMIT 1",
            (tenant_id, issue_id),
        )
        return rows[0][0] if rows else None

    def verify_chain(self, tenant_id: str, issue_id: str, expected_head: Optional[str] = None) -> ChainVerification:
        """Recompute every hash and link. Reports the first event that does not check out."""
        events = self.events(tenant_id, issue_id)

        def result(valid: bool, bad: Optional[int] = None, reason: Optional[str] = None) -> ChainVerification:
            return ChainVerification(tenant_id=tenant_id, issue_id=issue_id, valid=valid, events_checked=len(events),
                                     head_hash=events[-1].event_hash if events else None,
                                     first_bad_sequence=bad, reason=reason)

        previous = GENESIS_HASH
        for expected_seq, event in enumerate(events, start=1):
            if event.sequence_number != expected_seq:
                return result(False, expected_seq, f"Missing event: expected sequence {expected_seq}")
            if event.previous_event_hash != previous:
                return result(False, expected_seq, "Link to the previous event is broken")
            if not event.verify_integrity():
                return result(False, expected_seq, "Event content does not match its hash")
            previous = event.event_hash
        if expected_head is not None and previous != expected_head:
            return result(False, len(events) + 1, "Chain head differs from the anchored head: events were removed")
        return result(True)
