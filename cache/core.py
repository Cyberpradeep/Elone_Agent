"""TTL Cache Core (B9).

A thread-safe, size-limited cache shared by the four engine caches.

- Tenant isolation: every entry is keyed by (tenant_id, key). There is no
  call that reads across tenants.
- TTL: expired entries are never returned; they are removed on access.
- LRU: when full, the least recently used entry is evicted.
- Tags: entries carry tags such as "sop:SOP-WIN-014" or "host:prn-srv-01",
  so everything about one SOP or one host can be invalidated at once.
- Copies: values are deep-copied in and out, so a caller cannot change what
  another caller reads.

A failure inside the cache is always a miss, never a wrong answer.
"""

import copy
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, FrozenSet, Hashable, Iterable, Optional, Tuple

from pydantic import BaseModel, ConfigDict


class CacheStats(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    entries: int
    hits: int
    misses: int
    sets: int
    evictions: int
    expirations: int
    invalidations: int

    @property
    def hit_ratio(self) -> Optional[float]:
        total = self.hits + self.misses
        return round(self.hits / total, 4) if total else None


@dataclass
class _Entry:
    value: Any
    expires_at: float
    tags: FrozenSet[str] = field(default_factory=frozenset)


Key = Tuple[str, Hashable]


class TtlCache:
    def __init__(self, name: str, default_ttl_seconds: float, max_entries: int = 10_000,
                 clock: Callable[[], float] = time.monotonic):
        if default_ttl_seconds <= 0:
            raise ValueError("default_ttl_seconds must be positive")
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self.name = name
        self.default_ttl = default_ttl_seconds
        self.max_entries = max_entries
        self._clock = clock
        self._entries: "OrderedDict[Key, _Entry]" = OrderedDict()
        self._lock = threading.Lock()
        self._counts = dict(hits=0, misses=0, sets=0, evictions=0, expirations=0, invalidations=0)

    @staticmethod
    def _key(tenant_id: str, key: Hashable) -> Key:
        if not tenant_id or not isinstance(tenant_id, str):
            raise ValueError("tenant_id is required for every cache operation")
        return (tenant_id, key)

    def get(self, tenant_id: str, key: Hashable) -> Optional[Any]:
        k = self._key(tenant_id, key)
        with self._lock:
            entry = self._entries.get(k)
            if entry is None:
                self._counts["misses"] += 1
                return None
            if self._clock() >= entry.expires_at:
                del self._entries[k]
                self._counts["expirations"] += 1
                self._counts["misses"] += 1
                return None
            self._entries.move_to_end(k)
            self._counts["hits"] += 1
            value = entry.value
        return copy.deepcopy(value)

    def set(self, tenant_id: str, key: Hashable, value: Any, ttl_seconds: Optional[float] = None,
            tags: Iterable[str] = ()) -> None:
        k = self._key(tenant_id, key)
        ttl = self.default_ttl if ttl_seconds is None else ttl_seconds
        if ttl <= 0:
            return
        entry = _Entry(value=copy.deepcopy(value), expires_at=self._clock() + ttl, tags=frozenset(tags))
        with self._lock:
            self._entries[k] = entry
            self._entries.move_to_end(k)
            self._counts["sets"] += 1
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
                self._counts["evictions"] += 1

    def invalidate(self, tenant_id: str, key: Hashable) -> bool:
        k = self._key(tenant_id, key)
        with self._lock:
            removed = self._entries.pop(k, None) is not None
            if removed:
                self._counts["invalidations"] += 1
            return removed

    def invalidate_tag(self, tenant_id: str, tag: str) -> int:
        """Remove every entry of this tenant carrying tag."""
        self._key(tenant_id, "")
        with self._lock:
            doomed = [k for k, e in self._entries.items() if k[0] == tenant_id and tag in e.tags]
            for k in doomed:
                del self._entries[k]
            self._counts["invalidations"] += len(doomed)
            return len(doomed)

    def clear_tenant(self, tenant_id: str) -> int:
        self._key(tenant_id, "")
        with self._lock:
            doomed = [k for k in self._entries if k[0] == tenant_id]
            for k in doomed:
                del self._entries[k]
            self._counts["invalidations"] += len(doomed)
            return len(doomed)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    @property
    def stats(self) -> CacheStats:
        with self._lock:
            return CacheStats(name=self.name, entries=len(self._entries), **self._counts)
