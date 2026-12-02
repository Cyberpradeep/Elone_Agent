"""Server-Sent Events Stream (B8).

GET /api/v1/events/stream sends live terminal events as SSE.

- Login required; the tenant comes only from the token (team rule 1).
- Reconnect: the browser's EventSource resends the last `id` as the
  Last-Event-ID header and receives everything it missed. If the buffer has
  moved past that point, a `reset` event tells the console to reload the run
  history from the audit API.
- `retry:` tells the browser how long to wait before reconnecting.
- A comment line is sent as a heartbeat so proxies keep the connection open.
- follow=false returns the backlog and closes (catch-up and tests).
"""

import asyncio
import json
from typing import AsyncIterator, Awaitable, Callable, Optional

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse

from api.auth import AuthenticatedUser, get_current_user
from contracts.events import EventStatusEnum, StreamEvent
from events.bus import EventBus

RETRY_MS = 3000
HEARTBEAT_SECONDS = 15.0

_default_bus = EventBus()


def get_event_bus() -> EventBus:
    """Dependency; override in the app or tests to use another bus."""
    return _default_bus


def format_sse(item: StreamEvent) -> str:
    data = json.dumps(item.event.model_dump(mode="json"), separators=(",", ":"))
    return f"id: {item.seq}\nevent: engine_event\ndata: {data}\n\n"


def format_reset(last_seq: int) -> str:
    data = json.dumps({"reason": "EVENTS_EVICTED", "reload_from": "audit"})
    return f"id: {last_seq}\nevent: reset\ndata: {data}\n\n"


async def stream_events(
    bus: EventBus,
    tenant_id: str,
    last_seq: int = 0,
    issue_id: Optional[str] = None,
    agent: Optional[str] = None,
    status: Optional[EventStatusEnum] = None,
    follow: bool = True,
    is_disconnected: Optional[Callable[[], Awaitable[bool]]] = None,
    heartbeat_seconds: float = HEARTBEAT_SECONDS,
    poll_seconds: float = 1.0,
) -> AsyncIterator[str]:
    yield f"retry: {RETRY_MS}\n\n"
    position = last_seq
    first = True
    idle = 0.0
    while True:
        items, gap, head = bus.since(tenant_id, position, issue_id=issue_id, agent=agent, status=status)
        if first and gap:
            yield format_reset(head)
        first = False
        for item in items:
            yield format_sse(item)
        # Advance to the position this read covered (includes other tenants' and filtered-out events)
        position = max(position, head)
        if not follow:
            return
        if is_disconnected is not None and await is_disconnected():
            return
        got_new = await asyncio.to_thread(bus.wait_for_new, position, poll_seconds)
        if got_new:
            idle = 0.0
        else:
            idle += poll_seconds
            if idle >= heartbeat_seconds:
                idle = 0.0
                yield ": keep-alive\n\n"


router = APIRouter(prefix="/events", tags=["events"])


@router.get("/stream")
async def event_stream(
    request: Request,
    issue_id: Optional[str] = Query(default=None, pattern=r"^INC-\d{4,8}$"),
    agent: Optional[str] = Query(default=None, max_length=64),
    status: Optional[EventStatusEnum] = None,
    follow: bool = True,
    last_event_id: Optional[int] = Header(default=None, alias="Last-Event-ID", ge=0),
    user: AuthenticatedUser = Depends(get_current_user),
    bus: EventBus = Depends(get_event_bus),
) -> StreamingResponse:
    generator = stream_events(
        bus,
        user.tenant_id,
        last_seq=last_event_id or 0,
        issue_id=issue_id,
        agent=agent,
        status=status,
        follow=follow,
        is_disconnected=request.is_disconnected,
    )
    return StreamingResponse(
        generator,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )
