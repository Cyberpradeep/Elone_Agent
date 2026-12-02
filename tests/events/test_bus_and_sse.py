"""Event bus, SSE format, reconnect with Last-Event-ID, auth and tenant isolation."""

import asyncio
import json
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from api import create_api_app
from api.auth import AuthenticatedUser, create_access_token
from contracts.events import EngineEvent, EventStatusEnum
from events.bus import EventBus
from events.sse import format_sse, get_event_bus, stream_events


def _event(n, tenant="tenant-01", issue="INC-2041", agent="a5_executor", status=EventStatusEnum.INFO):
    return EngineEvent(event_id=f"EVT-{n:012x}", tenant_id=tenant, issue_id=issue, agent=agent,
                       event_type="TOOL_INVOKED", status=status, message=f"event {n}", timestamp=datetime(2026, 11, 24))


def _parse(body):
    """Parse an SSE body into (id, event, data) tuples, skipping comments and retry lines."""
    out = []
    for block in body.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line and not line.startswith(":"))
        if "data" in fields:
            out.append((int(fields["id"]), fields.get("event"), json.loads(fields["data"])))
    return out


# --- bus ---


def test_publish_assigns_increasing_ids_and_dedupes_redelivery():
    bus = EventBus()
    a, b = bus.publish(_event(1)), bus.publish(_event(2))
    assert (a.seq, b.seq) == (1, 2)
    assert bus.publish(_event(1)) is None  # Outbox redelivery
    assert bus.last_seq == 2


def test_since_filters_by_issue_agent_and_status():
    bus = EventBus()
    bus.publish(_event(1, issue="INC-2041"))
    bus.publish(_event(2, issue="INC-2042"))
    bus.publish(_event(3, agent="a6_verifier", status=EventStatusEnum.FAILED))
    assert [i.seq for i in bus.since("tenant-01", issue_id="INC-2042")[0]] == [2]
    assert [i.seq for i in bus.since("tenant-01", agent="a6_verifier")[0]] == [3]
    assert [i.seq for i in bus.since("tenant-01", status=EventStatusEnum.FAILED)[0]] == [3]
    assert [i.seq for i in bus.since("tenant-01", last_seq=1)[0]] == [2, 3]


def test_tenants_never_see_each_others_events():
    bus = EventBus()
    bus.publish(_event(1, tenant="tenant-01"))
    bus.publish(_event(2, tenant="tenant-02"))
    items, gap, head = bus.since("tenant-01")
    assert [i.event.tenant_id for i in items] == ["tenant-01"] and not gap and head == 2


def test_gap_reported_only_when_unseen_events_were_evicted():
    bus = EventBus(buffer_size=3)
    for n in range(1, 6):
        bus.publish(_event(n))
    items, gap, _ = bus.since("tenant-01", last_seq=1)
    assert gap and [i.seq for i in items] == [3, 4, 5]
    assert not bus.since("tenant-01", last_seq=2)[1]
    # Another tenant's eviction never causes a gap for this tenant
    other = EventBus(buffer_size=1)
    other.publish(_event(1, tenant="tenant-02"))
    other.publish(_event(2, tenant="tenant-02"))
    other.publish(_event(3))
    assert not other.since("tenant-01", last_seq=0)[1]


def test_wait_for_new():
    bus = EventBus()
    assert bus.wait_for_new(0, timeout=0.01) is False
    bus.publish(_event(1))
    assert bus.wait_for_new(0, timeout=0.01) is True


def test_sse_format():
    bus = EventBus()
    text = format_sse(bus.publish(_event(1)))
    assert text.startswith("id: 1\nevent: engine_event\ndata: {") and text.endswith("\n\n")


# --- stream generator ---


async def _collect(gen, n):
    out = []
    async for chunk in gen:
        out.append(chunk)
        if len(out) >= n:
            break
    await gen.aclose()
    return out


def test_stream_sends_retry_then_backlog_then_live_events():
    bus = EventBus()
    bus.publish(_event(1))

    async def scenario():
        gen = stream_events(bus, "tenant-01", poll_seconds=0.02)
        first_two = [await gen.__anext__(), await gen.__anext__()]
        bus.publish(_event(2))
        third = await gen.__anext__()
        await gen.aclose()
        return first_two + [third]

    chunks = asyncio.run(scenario())
    assert chunks[0] == "retry: 3000\n\n"
    assert chunks[1].startswith("id: 1\n") and chunks[2].startswith("id: 2\n")


def test_stream_sends_heartbeat_when_idle():
    chunks = asyncio.run(_collect(stream_events(EventBus(), "tenant-01", heartbeat_seconds=0.05,
                                                poll_seconds=0.02), 2))
    assert chunks[1] == ": keep-alive\n\n"


def test_stream_stops_when_client_disconnects():
    async def gone():
        return True

    chunks = asyncio.run(_collect(stream_events(EventBus(), "tenant-01", is_disconnected=gone), 10))
    assert chunks == ["retry: 3000\n\n"]


def test_stream_sends_reset_after_gap():
    bus = EventBus(buffer_size=2)
    for n in range(1, 5):
        bus.publish(_event(n))
    chunks = asyncio.run(_collect(stream_events(bus, "tenant-01", last_seq=1, follow=False), 10))
    assert chunks[1].startswith("id: 4\nevent: reset\n")


# --- HTTP route ---


@pytest.fixture
def client():
    bus = EventBus()
    app = create_api_app()
    app.dependency_overrides[get_event_bus] = lambda: bus
    return TestClient(app), bus


def _token(tenant="tenant-01"):
    return create_access_token(AuthenticatedUser(user_id="operator.one", tenant_id=tenant, roles=["operator"]))


def test_route_requires_login(client):
    http, _ = client
    assert http.get("/api/v1/events/stream?follow=false").status_code == 401
    assert http.get("/api/v1/events/stream?follow=false",
                    headers={"Authorization": "Bearer not-a-token"}).status_code == 401


def test_route_streams_only_the_callers_tenant(client):
    http, bus = client
    bus.publish(_event(1, tenant="tenant-01"))
    bus.publish(_event(2, tenant="tenant-02"))
    r = http.get("/api/v1/events/stream?follow=false", headers={"Authorization": f"Bearer {_token()}"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    assert [(i, d["tenant_id"]) for i, _, d in _parse(r.text)] == [(1, "tenant-01")]


def test_route_reconnect_with_last_event_id_resumes(client):
    http, bus = client
    for n in range(1, 4):
        bus.publish(_event(n))
    r = http.get("/api/v1/events/stream?follow=false",
                 headers={"Authorization": f"Bearer {_token()}", "Last-Event-ID": "2"})
    assert [i for i, _, _ in _parse(r.text)] == [3]


def test_route_filters_and_validates_query(client):
    http, bus = client
    bus.publish(_event(1, status=EventStatusEnum.FAILED))
    bus.publish(_event(2))
    auth = {"Authorization": f"Bearer {_token()}"}
    r = http.get("/api/v1/events/stream?follow=false&status=FAILED", headers=auth)
    assert [i for i, _, _ in _parse(r.text)] == [1]
    assert http.get("/api/v1/events/stream?follow=false&issue_id=DROP", headers=auth).status_code == 422
