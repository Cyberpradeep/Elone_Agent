"""Events and telemetry (B8): live SSE stream with reconnect, OpenTelemetry
traces, per-agent latency/tokens/cost, alert de-duplication and loop limits."""

from events.bus import EventBus
from events.dedupe import Alert, AlertDeduplicator, DedupeActionEnum, DedupeDecision
from events.loops import LoopDecision, LoopGuard
from events.mapping import to_engine_event
from events.telemetry import (
    AgentStats,
    ModelPrice,
    PriceTable,
    TelemetryCollector,
    agent_span,
    get_tracer,
)

__all__ = [
    "EventBus",
    "Alert",
    "AlertDeduplicator",
    "DedupeActionEnum",
    "DedupeDecision",
    "LoopDecision",
    "LoopGuard",
    "to_engine_event",
    "AgentStats",
    "ModelPrice",
    "PriceTable",
    "TelemetryCollector",
    "agent_span",
    "get_tracer",
]
