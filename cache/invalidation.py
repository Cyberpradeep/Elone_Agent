"""Cache Invalidation and the Cached Tool Invoker (B9).

CacheInvalidator clears caches when the world changes:
- Hub webhooks (already signature-checked by the Hub client):
  sop.deactivated, sop.superseded, sop.version_published -> drop that SOP
  from the knowledge and plan caches.
- Audit events (via the outbox relay): any state-changing tool call that may
  have taken effect drops that host from the resource-state and
  tool-response caches.

CachedToolInvoker wraps the tool registry for read-only callers
(diagnostics, discovery). It serves repeated reads from the tool-response
cache and drops a host's cached state as soon as it changes the host itself.
"""

import logging
from typing import Any, Dict, Optional, Tuple

from contracts.audit import AuditEvent, AuditEventTypeEnum
from contracts.execution import InvocationOutcomeEnum
from cache.caches import (
    KnowledgeCache,
    PlanCache,
    ResourceStateCache,
    ToolResponseCache,
    host_from_params,
    is_read_only,
)
from tools.adapters.base import AdapterResult
from tools.registry.registry import ToolRegistry

logger = logging.getLogger(__name__)

SOP_WEBHOOK_EVENTS = {"sop.deactivated", "sop.superseded", "sop.version_published"}


class CacheInvalidator:
    def __init__(self, knowledge: KnowledgeCache, plans: PlanCache, states: ResourceStateCache,
                 tools: ToolResponseCache):
        self.knowledge = knowledge
        self.plans = plans
        self.states = states
        self.tools = tools

    def on_hub_webhook(self, tenant_id: str, event_type: str, sop_id: str) -> int:
        if event_type not in SOP_WEBHOOK_EVENTS:
            logger.warning("Ignoring unknown Hub webhook type %s", event_type)
            return 0
        removed = self.knowledge.invalidate_sop(tenant_id, sop_id) + self.plans.invalidate_sop(tenant_id, sop_id)
        logger.info("Hub %s for %s: dropped %s cache entries", event_type, sop_id, removed)
        return removed

    def invalidate_host(self, tenant_id: str, host: str) -> int:
        return self.states.invalidate_host(tenant_id, host) + self.tools.invalidate_host(tenant_id, host)

    def on_audit_event(self, event: AuditEvent) -> int:
        """Drop cached state for a host after a call that may have changed it."""
        if event.event_type != AuditEventTypeEnum.TOOL_INVOKED or event.payload.get("phase") != "result":
            return 0
        inv = event.payload.get("invocation") or {}
        tool, operation = str(inv.get("tool_name", "")), str(inv.get("operation", ""))
        if is_read_only(tool, operation) or inv.get("outcome") == InvocationOutcomeEnum.REJECTED.value:
            return 0  # Nothing could have changed
        host = host_from_params(inv.get("parameters") or {})
        return self.invalidate_host(event.tenant_id, host) if host else 0


class CachedToolInvoker:
    """Registry calls with read-through caching for read-only operations."""

    def __init__(self, registry: ToolRegistry, tools: ToolResponseCache, invalidator: CacheInvalidator):
        self.registry = registry
        self.tools = tools
        self.invalidator = invalidator

    def invoke(self, tenant_id: str, tool: str, operation: str, params: Dict[str, Any], credential: Any = None,
               timeout_seconds: Optional[float] = None, use_cache: bool = True) -> Tuple[AdapterResult, bool]:
        """Returns (result, served_from_cache)."""
        read_only = is_read_only(tool, operation)
        if read_only and use_cache:
            cached = self.tools.get(tenant_id, tool, operation, params)
            if cached is not None:
                return cached, True

        result = self.registry.invoke(tool, operation, params, timeout_seconds=timeout_seconds, credential=credential)
        if read_only:
            self.tools.put(tenant_id, params, result)
        elif result.outcome != InvocationOutcomeEnum.REJECTED:
            host = host_from_params(params)
            if host:
                self.invalidator.invalidate_host(tenant_id, host)
        return result, False
