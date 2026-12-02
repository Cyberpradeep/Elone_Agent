"""Live event stream routes (B8). Login required on every route."""

from events.sse import get_event_bus, router

__all__ = ["router", "get_event_bus"]
