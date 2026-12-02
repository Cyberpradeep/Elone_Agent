"""Audit Sink used by the executor (A5).

"No audit, no action": the executor writes an audit event before every tool
call and does not call the tool if the write fails (edge case 23).

AuditSink is the interface (defined in audit.store). The durable
audit.SqliteAuditStore implements it for real runs; InMemoryAuditSink keeps a
hash-chained list of AuditEvents for quick unit tests.
"""

import threading
import uuid
from typing import Any, Dict, List

from audit.store import AuditSink, AuditUnavailableError
from contracts.audit import GENESIS_HASH, AuditEvent, AuditEventTypeEnum

__all__ = ["AuditSink", "AuditUnavailableError", "InMemoryAuditSink"]


class InMemoryAuditSink:
    """Hash-chained in-memory audit log."""

    def __init__(self):
        self.events: List[AuditEvent] = []
        self.available = True
        self._lock = threading.Lock()

    def record(self, event_type: AuditEventTypeEnum, issue_id: str, tenant_id: str, actor: str,
               payload: Dict[str, Any]) -> AuditEvent:
        with self._lock:
            if not self.available:
                raise AuditUnavailableError("Audit store is unavailable")
            previous = self.events[-1].event_hash if self.events else GENESIS_HASH
            event = AuditEvent.create(
                sequence_number=len(self.events) + 1,
                event_id=f"EVT-{uuid.uuid4().hex[:12]}",
                event_type=event_type,
                issue_id=issue_id,
                tenant_id=tenant_id,
                actor=actor,
                payload=payload,
                previous_event_hash=previous,
            )
            self.events.append(event)
            return event

    def verify_chain(self) -> bool:
        with self._lock:
            previous = GENESIS_HASH
            for event in self.events:
                if event.previous_event_hash != previous or not event.verify_integrity():
                    return False
                previous = event.event_hash
            return True
