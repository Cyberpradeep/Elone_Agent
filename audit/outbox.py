"""Transactional Outbox (B7).

Every audit event writes an outbox message in the same transaction, so a
message exists if and only if the event was stored. OutboxRelay delivers
messages to a publisher (live event stream, SIEM, ServiceNow sync) in order,
at least once. A failed delivery stops the batch so order is kept; after
max_attempts a message is moved to DEAD for a human to look at.

Consumers must de-duplicate by event_id (delivery is at-least-once).
"""

import json
import logging
from datetime import datetime
from typing import Any, Callable, Dict, List

from pydantic import BaseModel, ConfigDict

from audit.db import AuditDatabase

logger = logging.getLogger(__name__)

Publisher = Callable[[Dict[str, Any]], None]


class OutboxMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: int
    event_id: str
    tenant_id: str
    issue_id: str
    event_type: str
    message: Dict[str, Any]
    attempts: int


class RelayStats(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    published: int = 0
    failed: int = 0
    dead: int = 0


class OutboxRelay:
    def __init__(self, db: AuditDatabase, publish: Publisher, batch_size: int = 100, max_attempts: int = 10):
        self.db = db
        self.publish = publish
        self.batch_size = batch_size
        self.max_attempts = max_attempts

    def pending(self, limit: int = 100) -> List[OutboxMessage]:
        rows = self.db.query(
            "SELECT id, event_id, tenant_id, issue_id, event_type, message, attempts FROM outbox "
            "WHERE status = 'PENDING' ORDER BY id LIMIT ?",
            (limit,),
        )
        return [OutboxMessage(id=r[0], event_id=r[1], tenant_id=r[2], issue_id=r[3], event_type=r[4],
                              message=json.loads(r[5]), attempts=r[6]) for r in rows]

    def counts(self) -> Dict[str, int]:
        return {status: count for status, count in self.db.query("SELECT status, COUNT(*) FROM outbox GROUP BY status")}

    def _mark(self, sql: str, params: tuple) -> None:
        with self.db.transaction() as conn:
            conn.execute(sql, params)

    def relay_once(self) -> RelayStats:
        """Deliver pending messages in order until one fails."""
        published = failed = dead = 0
        for msg in self.pending(self.batch_size):
            try:
                self.publish(msg.message)
            except Exception as e:
                attempts = msg.attempts + 1
                status = "DEAD" if attempts >= self.max_attempts else "PENDING"
                logger.warning("Outbox delivery of %s failed (attempt %s): %s", msg.event_id, attempts,
                               type(e).__name__)
                self._mark("UPDATE outbox SET attempts = ?, last_error = ?, status = ? WHERE id = ?",
                           (attempts, type(e).__name__, status, msg.id))
                if status == "DEAD":
                    logger.error("Outbox message %s moved to DEAD after %s attempts", msg.event_id, attempts)
                    dead += 1
                    continue  # Dead messages no longer hold up the queue
                failed += 1
                break
            self._mark("UPDATE outbox SET status = 'PUBLISHED', attempts = ?, published_at = ? WHERE id = ?",
                       (msg.attempts + 1, datetime.utcnow().isoformat(), msg.id))
            published += 1
        return RelayStats(published=published, failed=failed, dead=dead)
