"""Telemetry: OpenTelemetry traces and per-agent latency, tokens and cost (B8).

Every agent's work runs inside agent_span(). It opens an OpenTelemetry span
(exported wherever the TracerProvider sends it) and records the same numbers
in the TelemetryCollector, which feeds the console's agent monitor.

The numbers come only from real activity: measured latency, token counts the
LLM client reports, and tool calls and retries read from audit events.
Prices per model come from configuration (ELONE_MODEL_PRICES), never from
code; a model with no price shows cost as unknown rather than zero.
"""

import contextlib
import json
import os
import threading
import time
from datetime import datetime
from typing import Dict, Iterator, List, Mapping, Optional, Tuple

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode, Tracer
from pydantic import BaseModel, ConfigDict, Field

from contracts.audit import AuditEvent, AuditEventTypeEnum

INSTRUMENTATION_NAME = "elone.execution_engine"


class ModelPrice(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    input_per_1k_usd: float = Field(..., ge=0)
    output_per_1k_usd: float = Field(..., ge=0)


class PriceTable:
    """Model -> price, loaded from configuration."""

    def __init__(self, prices: Optional[Mapping[str, ModelPrice]] = None):
        self._prices = dict(prices or {})

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "PriceTable":
        """ELONE_MODEL_PRICES='{"<model>": {"input_per_1k_usd": 0.0, "output_per_1k_usd": 0.0}}'"""
        raw = env.get("ELONE_MODEL_PRICES")
        if not raw:
            return cls()
        data = json.loads(raw)
        return cls({name: ModelPrice.model_validate(p) for name, p in data.items()})

    def cost(self, model: str, tokens_in: int, tokens_out: int) -> Optional[float]:
        price = self._prices.get(model)
        if price is None:
            return None
        return round(tokens_in / 1000 * price.input_per_1k_usd + tokens_out / 1000 * price.output_per_1k_usd, 6)


class AgentStats(BaseModel):
    """One row of the agent monitor."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    agent: str
    status: str = "IDLE"  # IDLE | WORKING | ERROR
    current_task: Optional[str] = None
    calls: int = 0
    latency_ms_total: int = 0
    latency_ms_last: Optional[int] = None
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    cost_complete: bool = True  # False if any call used a model with no configured price
    tool_calls: int = 0
    retries: int = 0
    last_error: Optional[str] = None
    updated_at: Optional[datetime] = None

    @property
    def latency_ms_avg(self) -> Optional[int]:
        return self.latency_ms_total // self.calls if self.calls else None


Key = Tuple[str, str, str]  # tenant, issue, agent


class TelemetryCollector:
    def __init__(self, prices: Optional[PriceTable] = None):
        self.prices = prices or PriceTable()
        self._stats: Dict[Key, AgentStats] = {}
        self._lock = threading.Lock()

    def _update(self, tenant: str, issue: str, agent: str, **changes) -> AgentStats:
        with self._lock:
            key = (tenant, issue, agent)
            current = self._stats.get(key) or AgentStats(agent=agent)
            updated = current.model_copy(update={**changes, "updated_at": datetime.utcnow()})
            self._stats[key] = updated
            return updated

    def get(self, tenant: str, issue: str, agent: str) -> AgentStats:
        with self._lock:
            return self._stats.get((tenant, issue, agent)) or AgentStats(agent=agent)

    def mark_working(self, tenant: str, issue: str, agent: str, task: str) -> None:
        self._update(tenant, issue, agent, status="WORKING", current_task=task[:200])

    def record_call(self, tenant: str, issue: str, agent: str, latency_ms: int, tokens_in: int = 0,
                    tokens_out: int = 0, model: Optional[str] = None, error: Optional[str] = None) -> AgentStats:
        current = self.get(tenant, issue, agent)
        cost = self.prices.cost(model, tokens_in, tokens_out) if model else 0.0
        return self._update(
            tenant, issue, agent,
            status="ERROR" if error else "IDLE",
            current_task=None,
            calls=current.calls + 1,
            latency_ms_total=current.latency_ms_total + latency_ms,
            latency_ms_last=latency_ms,
            tokens_in=current.tokens_in + tokens_in,
            tokens_out=current.tokens_out + tokens_out,
            cost_usd=round(current.cost_usd + (cost or 0.0), 6),
            cost_complete=current.cost_complete and cost is not None,
            last_error=error or current.last_error,
        )

    def ingest_audit_event(self, event: AuditEvent) -> None:
        """Count tool calls, retries and errors per agent from the audit stream."""
        if event.event_type != AuditEventTypeEnum.TOOL_INVOKED or event.payload.get("phase") != "result":
            return
        inv = event.payload.get("invocation") or {}
        current = self.get(event.tenant_id, event.issue_id, event.actor)
        attempt = inv.get("attempt") if isinstance(inv.get("attempt"), int) else 1
        error = inv.get("error_code")
        self._update(
            event.tenant_id, event.issue_id, event.actor,
            tool_calls=current.tool_calls + 1,
            retries=current.retries + (1 if attempt > 1 else 0),
            last_error=error or current.last_error,
        )

    def snapshot(self, tenant: str, issue: str) -> List[AgentStats]:
        """Agent monitor rows for one run, sorted by agent name."""
        with self._lock:
            rows = [s for (t, i, _), s in self._stats.items() if t == tenant and i == issue]
        return sorted(rows, key=lambda s: s.agent)

    def run_totals(self, tenant: str, issue: str) -> Dict[str, object]:
        rows = self.snapshot(tenant, issue)
        return {
            "tokens_in": sum(r.tokens_in for r in rows),
            "tokens_out": sum(r.tokens_out for r in rows),
            "cost_usd": round(sum(r.cost_usd for r in rows), 6),
            "cost_complete": all(r.cost_complete for r in rows),
            "tool_calls": sum(r.tool_calls for r in rows),
            "retries": sum(r.retries for r in rows),
        }


class AgentSpanHandle:
    """Handle yielded inside agent_span() to report tokens and errors."""

    def __init__(self, span):
        self.span = span
        self.tokens_in = 0
        self.tokens_out = 0
        self.model: Optional[str] = None
        self.error: Optional[str] = None

    def add_tokens(self, model: str, tokens_in: int, tokens_out: int) -> None:
        self.model = model
        self.tokens_in += max(0, tokens_in)
        self.tokens_out += max(0, tokens_out)

    def set_error(self, code: str) -> None:
        self.error = code


def get_tracer(provider: Optional[trace.TracerProvider] = None) -> Tracer:
    return (provider or trace.get_tracer_provider()).get_tracer(INSTRUMENTATION_NAME)


@contextlib.contextmanager
def agent_span(
    collector: TelemetryCollector,
    tracer: Tracer,
    tenant_id: str,
    issue_id: str,
    agent: str,
    task: str,
) -> Iterator[AgentSpanHandle]:
    """Trace one unit of agent work and record its latency, tokens and cost."""
    collector.mark_working(tenant_id, issue_id, agent, task)
    started = time.perf_counter()
    with tracer.start_as_current_span(f"agent.{agent}") as span:
        span.set_attribute("elone.tenant_id", tenant_id)
        span.set_attribute("elone.issue_id", issue_id)
        span.set_attribute("elone.agent", agent)
        span.set_attribute("elone.task", task[:200])
        handle = AgentSpanHandle(span)
        try:
            yield handle
        except Exception as e:
            handle.error = handle.error or type(e).__name__
            raise
        finally:
            latency_ms = int((time.perf_counter() - started) * 1000)
            stats = collector.record_call(tenant_id, issue_id, agent, latency_ms, handle.tokens_in,
                                          handle.tokens_out, handle.model, handle.error)
            span.set_attribute("elone.latency_ms", latency_ms)
            span.set_attribute("elone.tokens_in", handle.tokens_in)
            span.set_attribute("elone.tokens_out", handle.tokens_out)
            if handle.model:
                span.set_attribute("elone.model", handle.model)
                cost = collector.prices.cost(handle.model, handle.tokens_in, handle.tokens_out)
                if cost is not None:
                    span.set_attribute("elone.cost_usd", cost)
            if handle.error:
                span.set_status(Status(StatusCode.ERROR, handle.error))
                span.set_attribute("elone.error_code", handle.error)
