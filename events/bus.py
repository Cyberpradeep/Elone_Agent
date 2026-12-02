"""Event Bus for the Live Stream (B8).

Holds the most recent events per tenant in a ring buffer, each with a
stream sequence number (the SSE `id`). A client that reconnects with
Last-Event-ID gets every event it missed. If it was away so long that the
buffer moved past its last ID, it is told to reload (gap) instead of silently
missing events.

The outbox delivers at least once, so the bus drops events it has already
seen (by audit event ID).
"""

import threading
from collections import OrderedDict, deque
from typing import Any, Deque, Dict, List, Optional, Tuple

from contracts.audit import AuditEvent
from contracts.events import EngineEvent, EventStatusEnum, StreamEvent
from events.mapping import to_engine_event


class EventBus:
    def __init__(self, buffer_size: int = 5000, dedupe_window: int = 20000):
        self._buffer_size = buffer_size
        self._buffers: Dict[str, Deque[StreamEvent]] = {}
        self._evicted_up_to: Dict[str, int] = {}  # Highest seq dropped from each tenant's buffer
        self._seen: "OrderedDict[str, None]" = OrderedDict()
        self._dedupe_window = dedupe_window
        self._seq = 0
        self._cond = threading.Condition()

    @property
    def last_seq(self) -> int:
        with self._cond:
            return self._seq

    def publish(self, event: EngineEvent) -> Optional[StreamEvent]:
        """Add an event. Returns None if it was a duplicate delivery."""
        with self._cond:
            if event.event_id in self._seen:
                return None
            self._seen[event.event_id] = None
            if len(self._seen) > self._dedupe_window:
                self._seen.popitem(last=False)
            self._seq += 1
            item = StreamEvent(seq=self._seq, event=event)
            buffer = self._buffers.setdefault(event.tenant_id, deque(maxlen=self._buffer_size))
            if len(buffer) == self._buffer_size:
                self._evicted_up_to[event.tenant_id] = buffer[0].seq
            buffer.append(item)
            self._cond.notify_all()
            return item

    def publish_outbox_message(self, message: Dict[str, Any]) -> Optional[StreamEvent]:
        """Publisher for audit.OutboxRelay: message is a serialized AuditEvent."""
        return self.publish(to_engine_event(AuditEvent.model_validate(message)))

    def since(
        self,
        tenant_id: str,
        last_seq: int = 0,
        issue_id: Optional[str] = None,
        agent: Optional[str] = None,
        status: Optional[EventStatusEnum] = None,
    ) -> Tuple[List[StreamEvent], bool, int]:
        """Events for a tenant after last_seq, filtered.

        Returns (events, gap, head): gap is True if events the client never saw were evicted;
        head is the stream position this read covers, taken under the same lock.
        """
        with self._cond:
            buffer = list(self._buffers.get(tenant_id, ()))
            gap = last_seq < self._evicted_up_to.get(tenant_id, 0)
            head = self._seq
        items = [
            item for item in buffer
            if item.seq > last_seq
            and (issue_id is None or item.event.issue_id == issue_id)
            and (agent is None or item.event.agent == agent)
            and (status is None or item.event.status == status)
        ]
        return items, gap, head

    def wait_for_new(self, last_seq: int, timeout: float) -> bool:
        """Block until any event newer than last_seq exists, or timeout. Returns True if there is one."""
        with self._cond:
            return self._cond.wait_for(lambda: self._seq > last_seq, timeout=timeout)
