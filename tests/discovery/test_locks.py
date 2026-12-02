"""Tests for resource leases and fencing tokens (edge case 20)."""

import threading
from datetime import datetime, timedelta

import pytest

from agents.a3_discovery.locks import InMemoryLockManager, LockConflictError, StaleLeaseError

T0 = datetime(2026, 11, 24, 9, 0, 0)
KEY = "tenant-01/host/prn-srv-01/service/spooler"


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def locks(clock):
    return InMemoryLockManager(clock=clock)


def test_acquire_gives_lease_with_first_token(locks):
    lease = locks.acquire(KEY, "run-A", ttl_seconds=60)
    assert lease.fencing_token == 1
    assert lease.expires_at == T0 + timedelta(seconds=60)
    assert locks.holder(KEY).owner == "run-A"


def test_second_run_is_refused_while_lease_is_live(locks):
    """Edge case 20: two runs change the same resource."""
    locks.acquire(KEY, "run-A")
    with pytest.raises(LockConflictError) as e:
        locks.acquire(KEY, "run-B")
    assert e.value.holder == "run-A" and e.value.code == "LOCK_CONFLICT"


def test_same_owner_reacquire_extends_and_keeps_token(locks, clock):
    first = locks.acquire(KEY, "run-A", ttl_seconds=60)
    clock.advance(30)
    second = locks.acquire(KEY, "run-A", ttl_seconds=60)
    assert second.fencing_token == first.fencing_token
    assert second.expires_at == T0 + timedelta(seconds=90)


def test_expired_lease_can_be_taken_with_higher_token_and_old_one_is_stale(locks, clock):
    """A paused worker whose lease expired must not act after another run took over."""
    old = locks.acquire(KEY, "run-A", ttl_seconds=60)
    clock.advance(61)
    new = locks.acquire(KEY, "run-B", ttl_seconds=60)
    assert new.fencing_token == 2
    locks.validate(new)
    with pytest.raises(StaleLeaseError):
        locks.validate(old)
    assert locks.release(old) is False  # Stale owner cannot release the new lease
    assert locks.holder(KEY).owner == "run-B"


def test_tokens_keep_rising_after_release(locks):
    a = locks.acquire(KEY, "run-A")
    locks.release(a)
    b = locks.acquire(KEY, "run-B")
    assert b.fencing_token == a.fencing_token + 1


def test_validate_fails_after_release_or_expiry(locks, clock):
    lease = locks.acquire(KEY, "run-A", ttl_seconds=10)
    clock.advance(10)
    with pytest.raises(StaleLeaseError):
        locks.validate(lease)
    lease = locks.acquire(KEY, "run-A", ttl_seconds=10)
    locks.release(lease)
    with pytest.raises(StaleLeaseError):
        locks.validate(lease)


def test_renew_extends_live_lease_only(locks, clock):
    lease = locks.acquire(KEY, "run-A", ttl_seconds=10)
    clock.advance(5)
    renewed = locks.renew(lease, ttl_seconds=10)
    assert renewed.expires_at == T0 + timedelta(seconds=15)
    clock.advance(20)
    with pytest.raises(StaleLeaseError):
        locks.renew(renewed)


@pytest.mark.parametrize("ttl", [0, 601])
def test_ttl_bounds(locks, ttl):
    with pytest.raises(ValueError):
        locks.acquire(KEY, "run-A", ttl_seconds=ttl)


def test_acquire_all_is_all_or_nothing(locks):
    locks.acquire("k/2", "run-B")
    with pytest.raises(LockConflictError):
        locks.acquire_all(["k/1", "k/2", "k/3"], "run-A")
    assert locks.holder("k/1") is None  # Rolled back
    assert locks.holder("k/3") is None
    assert locks.holder("k/2").owner == "run-B"


def test_acquire_all_deduplicates_and_sorts(locks):
    leases = locks.acquire_all(["k/b", "k/a", "k/b"], "run-A")
    assert [l.resource_key for l in leases] == ["k/a", "k/b"]


def test_release_all_for_a_run(locks):
    locks.acquire_all(["k/1", "k/2"], "run-A")
    locks.acquire("k/3", "run-B")
    assert locks.release_all("run-A") == 2
    assert locks.holder("k/3").owner == "run-B"


def test_concurrent_acquire_has_exactly_one_winner():
    locks = InMemoryLockManager()
    winners, barrier = [], threading.Barrier(10)

    def attempt(n):
        barrier.wait()
        try:
            locks.acquire(KEY, f"run-{n}")
            winners.append(n)
        except LockConflictError:
            pass

    threads = [threading.Thread(target=attempt, args=(n,)) for n in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(winners) == 1
