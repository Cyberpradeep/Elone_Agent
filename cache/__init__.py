"""Caches (B9): knowledge, plan, resource-state and tool-response caches with
tenant isolation, TTL and invalidation."""

from cache.caches import (
    KnowledgeCache,
    PlanCache,
    ResourceStateCache,
    ToolResponseCache,
    host_from_params,
    host_tag,
    sop_tag,
)
from cache.core import CacheStats, TtlCache
from cache.invalidation import SOP_WEBHOOK_EVENTS, CacheInvalidator, CachedToolInvoker


class EngineCaches:
    """The four caches and their invalidator, built together."""

    def __init__(self, clock=None):
        self.knowledge = KnowledgeCache(clock=clock)
        self.plans = PlanCache(clock=clock)
        self.states = ResourceStateCache(clock=clock)
        self.tools = ToolResponseCache(clock=clock)
        self.invalidator = CacheInvalidator(self.knowledge, self.plans, self.states, self.tools)

    def stats(self):
        return [c.cache.stats for c in (self.knowledge, self.plans, self.states, self.tools)]


__all__ = [
    "KnowledgeCache",
    "PlanCache",
    "ResourceStateCache",
    "ToolResponseCache",
    "host_from_params",
    "host_tag",
    "sop_tag",
    "CacheStats",
    "TtlCache",
    "SOP_WEBHOOK_EVENTS",
    "CacheInvalidator",
    "CachedToolInvoker",
    "EngineCaches",
]
