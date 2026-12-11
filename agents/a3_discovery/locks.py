"""Resource Locks with Leases and Fencing Tokens (A3, edge case 20).

A run must hold a lease on every resource it changes. Leases expire on their
own (so a crashed worker cannot block a resource forever) and can be renewed
by their owner.

Every new lease on a resource gets a fencing token one higher than the last.
Before each change the executor calls validate(lease): if the lease expired
and another run took the resource, the old run's token is stale and its
change is refused. This stops a slow or paused worker from acting on a
resource it no longer owns.

This in-memory manager serves one engine process. A shared store (Redis or
PostgreSQL) must replace it before running more than one worker.
"""

import threading
import uuid
from datetime import datetime, timedelta
from typing import Callable, Dict, Iterable, List, Optional, Protocol

from contracts.discovery import ResourceLease

DEFAULT_TTL_SECONDS = 120
MAX_TTL_SECONDS = 600


class ResourceLockManager(Protocol):
    """Lease interface shared by in-memory and durable lock managers."""

    def acquire_all(
        self, resource_keys: Iterable[str], owner: str, ttl_seconds: int = DEFAULT_TTL_SECONDS
    ) -> List[ResourceLease]: ...

    def validate(self, lease: ResourceLease) -> None: ...

    def release_all(self, owner: str) -> int: ...


class LockError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class LockConflictError(LockError):
    """Another run holds a live lease on the resource."""

    def __init__(self, resource_key: str, holder: str, expires_at: datetime):
        super().__init__(
            "LOCK_CONFLICT",
            f"'{resource_key}' is locked by run '{holder}' until {expires_at.isoformat()}",
        )
        self.resource_key = resource_key
        self.holder = holder


class StaleLeaseError(LockError):
    """The lease expired, was released, or was superseded by a newer fencing token."""

    def __init__(self, message: str):
        super().__init__("STALE_LEASE", message)


class InMemoryLockManager:
    """Thread-safe lease locks with monotonic fencing tokens per resource."""

    def __init__(self, clock: Callable[[], datetime] = datetime.utcnow, max_ttl_seconds: int = MAX_TTL_SECONDS):
        self._clock = clock
        self._max_ttl = max_ttl_seconds
        self._held: Dict[str, ResourceLease] = {}
        self._last_token: Dict[str, int] = {}
        self._lock = threading.Lock()

    def _ttl(self, ttl_seconds: int) -> timedelta:
        if not 1 <= ttl_seconds <= self._max_ttl:
            raise ValueError(f"Lease TTL must be between 1 and {self._max_ttl} seconds")
        return timedelta(seconds=ttl_seconds)

    def _live(self, resource_key: str, now: datetime) -> Optional[ResourceLease]:
        lease = self._held.get(resource_key)
        if lease and lease.expires_at > now:
            return lease
        return None

    def acquire(self, resource_key: str, owner: str, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> ResourceLease:
        """Take the resource for owner. Re-acquiring by the same owner extends the existing lease."""
        ttl = self._ttl(ttl_seconds)
        with self._lock:
            now = self._clock()
            current = self._live(resource_key, now)
            if current and current.owner != owner:
                raise LockConflictError(resource_key, current.owner, current.expires_at)
            if current:  # Same owner: extend, keep the token
                lease = current.model_copy(update={"expires_at": now + ttl})
            else:
                token = self._last_token.get(resource_key, 0) + 1
                self._last_token[resource_key] = token
                lease = ResourceLease(
                    lease_id=f"LSE-{uuid.uuid4().hex[:12]}",
                    resource_key=resource_key,
                    owner=owner,
                    fencing_token=token,
                    acquired_at=now,
                    expires_at=now + ttl,
                )
            self._held[resource_key] = lease
            return lease

    def acquire_all(self, resource_keys: Iterable[str], owner: str, ttl_seconds: int = DEFAULT_TTL_SECONDS
                    ) -> List[ResourceLease]:
        """All-or-nothing: take every resource, or release what was taken and raise.

        Keys are taken in sorted order so two runs never wait on each other in a cycle.
        """
        acquired: List[ResourceLease] = []
        try:
            for key in sorted(set(resource_keys)):
                acquired.append(self.acquire(key, owner, ttl_seconds))
        except LockError:
            for lease in acquired:
                self.release(lease)
            raise
        return acquired

    def validate(self, lease: ResourceLease) -> None:
        """Raise StaleLeaseError unless this lease is still the live, newest lease on its resource."""
        with self._lock:
            now = self._clock()
            current = self._live(lease.resource_key, now)
            if current is None:
                raise StaleLeaseError(f"Lease {lease.lease_id} on '{lease.resource_key}' expired or was released")
            if current.fencing_token != lease.fencing_token or current.owner != lease.owner:
                raise StaleLeaseError(
                    f"Lease {lease.lease_id} (token {lease.fencing_token}) was superseded by "
                    f"token {current.fencing_token} held by '{current.owner}'"
                )

    def renew(self, lease: ResourceLease, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> ResourceLease:
        """Extend a lease the owner still holds."""
        ttl = self._ttl(ttl_seconds)
        self.validate(lease)
        with self._lock:
            renewed = lease.model_copy(update={"expires_at": self._clock() + ttl})
            self._held[lease.resource_key] = renewed
            return renewed

    def release(self, lease: ResourceLease) -> bool:
        """Release a lease if it is still the current one. Returns False if it was already gone."""
        with self._lock:
            current = self._held.get(lease.resource_key)
            if current and current.fencing_token == lease.fencing_token and current.owner == lease.owner:
                del self._held[lease.resource_key]
                return True
            return False

    def release_all(self, owner: str) -> int:
        """Release every lease held by a run (cancel, kill switch, completion)."""
        with self._lock:
            keys = [key for key, lease in self._held.items() if lease.owner == owner]
            for key in keys:
                del self._held[key]
            return len(keys)

    def holder(self, resource_key: str) -> Optional[ResourceLease]:
        with self._lock:
            return self._live(resource_key, self._clock())
