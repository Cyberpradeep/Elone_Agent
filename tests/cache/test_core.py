"""TTL cache core: tenant isolation, expiry, LRU, tags, copies, stats."""

import threading

import pytest

from cache.core import TtlCache


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def cache(clock):
    return TtlCache("test", default_ttl_seconds=60, max_entries=3, clock=clock)


def test_set_and_get(cache):
    cache.set("tenant-01", "k", {"v": 1})
    assert cache.get("tenant-01", "k") == {"v": 1}


def test_tenants_are_isolated(cache):
    cache.set("tenant-01", "k", "one")
    cache.set("tenant-02", "k", "two")
    assert cache.get("tenant-01", "k") == "one" and cache.get("tenant-02", "k") == "two"
    assert cache.get("tenant-03", "k") is None


@pytest.mark.parametrize("tenant", ["", None])
def test_tenant_is_required(cache, tenant):
    with pytest.raises(ValueError):
        cache.set(tenant, "k", 1)
    with pytest.raises(ValueError):
        cache.get(tenant, "k")
    with pytest.raises(ValueError):
        cache.invalidate_tag(tenant, "t")


def test_expired_entries_are_never_returned(cache, clock):
    cache.set("tenant-01", "k", 1, ttl_seconds=10)
    clock.now += 9.99
    assert cache.get("tenant-01", "k") == 1
    clock.now += 0.01
    assert cache.get("tenant-01", "k") is None
    assert cache.stats.expirations == 1 and len(cache) == 0


def test_zero_ttl_is_not_stored(cache):
    cache.set("tenant-01", "k", 1, ttl_seconds=0)
    assert cache.get("tenant-01", "k") is None


def test_least_recently_used_is_evicted(cache):
    for k in ("a", "b", "c"):
        cache.set("tenant-01", k, k)
    cache.get("tenant-01", "a")  # a is now most recent
    cache.set("tenant-01", "d", "d")
    assert cache.get("tenant-01", "b") is None
    assert cache.get("tenant-01", "a") == "a"
    assert cache.stats.evictions == 1


def test_values_are_copied_in_and_out(cache):
    original = {"steps": [1]}
    cache.set("tenant-01", "k", original)
    original["steps"].append(2)
    read = cache.get("tenant-01", "k")
    read["steps"].append(3)
    assert cache.get("tenant-01", "k") == {"steps": [1]}


def test_invalidate_key_tag_and_tenant(cache):
    cache.set("tenant-01", "a", 1, tags=["host:x"])
    cache.set("tenant-01", "b", 2, tags=["host:x"])
    cache.set("tenant-02", "a", 3, tags=["host:x"])
    assert cache.invalidate_tag("tenant-01", "host:x") == 2
    assert cache.get("tenant-02", "a") == 3  # Other tenant untouched
    assert cache.invalidate("tenant-02", "a") is True and cache.invalidate("tenant-02", "a") is False
    cache.set("tenant-01", "c", 1)
    assert cache.clear_tenant("tenant-01") == 1


def test_stats(cache):
    cache.set("tenant-01", "k", 1)
    cache.get("tenant-01", "k")
    cache.get("tenant-01", "missing")
    s = cache.stats
    assert (s.hits, s.misses, s.sets, s.entries, s.hit_ratio) == (1, 1, 1, 1, 0.5)
    assert TtlCache("empty", 1).stats.hit_ratio is None


@pytest.mark.parametrize("ttl,size", [(0, 1), (1, 0)])
def test_bad_configuration(ttl, size):
    with pytest.raises(ValueError):
        TtlCache("x", ttl, size)


def test_concurrent_use_is_safe():
    cache = TtlCache("c", 60, max_entries=50)

    def worker(n):
        for i in range(200):
            cache.set("tenant-01", (n, i % 60), i)
            cache.get("tenant-01", (n, (i * 7) % 60))

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(cache) == 50
