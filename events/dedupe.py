"""Alert De-duplication and Storm Control (B8).

Incoming monitoring alerts are fingerprinted by tenant, source, host and
check. Rules, in order:

1. A host with an engine run in progress: the alert is merged into that run
   (the engine's own restart can raise alerts; it must not start a new run).
2. Same fingerprint as an open issue within the window: merged as a duplicate
   (INC-2041 "duplicate alert merged").
3. Alert storm (edge case 34): more than storm_threshold new alerts for one
   tenant inside storm_window_seconds. New alerts are folded into one storm
   issue for a human, instead of starting dozens of automated runs.
4. Otherwise: a new issue.
"""

import hashlib
import threading
from collections import deque
from datetime import datetime, timedelta
from enum import Enum
from typing import Callable, Deque, Dict, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field


class Alert(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str = Field(..., min_length=3, max_length=64)
    source: str = Field(..., min_length=2, max_length=64)
    host: str = Field(..., min_length=1, max_length=253)
    check: str = Field(..., min_length=2, max_length=128)
    severity: str = Field(default="warning", max_length=32)
    message: str = Field(default="", max_length=1000)

    @property
    def fingerprint(self) -> str:
        key = "|".join([self.tenant_id, self.source.lower(), self.host.lower(), self.check.lower()])
        return hashlib.sha256(key.encode("utf-8")).hexdigest()


class DedupeActionEnum(str, Enum):
    NEW = "NEW"
    MERGED_DUPLICATE = "MERGED_DUPLICATE"
    MERGED_ACTIVE_RUN = "MERGED_ACTIVE_RUN"
    STORM_SUPPRESSED = "STORM_SUPPRESSED"


class DedupeDecision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    action: DedupeActionEnum
    issue_id: str
    fingerprint: str
    duplicate_count: int = Field(..., ge=1, description="Alerts merged into this issue so far, including this one")
    starts_automated_run: bool


class _Open(BaseModel):
    issue_id: str
    last_seen: datetime
    count: int


class AlertDeduplicator:
    def __init__(
        self,
        new_issue_id: Callable[[Alert], str],
        window_seconds: int = 900,
        storm_threshold: int = 20,
        storm_window_seconds: int = 60,
        clock: Callable[[], datetime] = datetime.utcnow,
    ):
        self._new_issue_id = new_issue_id
        self._window = timedelta(seconds=window_seconds)
        self._storm_threshold = storm_threshold
        self._storm_window = timedelta(seconds=storm_window_seconds)
        self._clock = clock
        self._open: Dict[str, _Open] = {}
        self._active_hosts: Dict[Tuple[str, str], str] = {}
        self._recent_new: Dict[str, Deque[datetime]] = {}
        self._storm_issue: Dict[str, _Open] = {}
        self._lock = threading.Lock()

    # --- engine run tracking ---

    def mark_run_active(self, tenant_id: str, host: str, issue_id: str) -> None:
        with self._lock:
            self._active_hosts[(tenant_id, host.lower())] = issue_id

    def clear_run(self, tenant_id: str, host: str) -> None:
        with self._lock:
            self._active_hosts.pop((tenant_id, host.lower()), None)

    def close_issue(self, issue_id: str) -> None:
        """Issue resolved: later alerts with its fingerprint open a new issue."""
        with self._lock:
            for fp in [fp for fp, o in self._open.items() if o.issue_id == issue_id]:
                del self._open[fp]

    # --- ingestion ---

    def ingest(self, alert: Alert) -> DedupeDecision:
        now = self._clock()
        fp = alert.fingerprint

        def decision(action: DedupeActionEnum, issue_id: str, count: int, starts: bool) -> DedupeDecision:
            return DedupeDecision(action=action, issue_id=issue_id, fingerprint=fp, duplicate_count=count,
                                  starts_automated_run=starts)

        with self._lock:
            # 1. Host already being worked on by the engine
            active = self._active_hosts.get((alert.tenant_id, alert.host.lower()))
            if active:
                return decision(DedupeActionEnum.MERGED_ACTIVE_RUN, active, 1, False)

            # 2. Duplicate of an open issue
            existing = self._open.get(fp)
            if existing and now - existing.last_seen <= self._window:
                existing.count += 1
                existing.last_seen = now
                return decision(DedupeActionEnum.MERGED_DUPLICATE, existing.issue_id, existing.count, False)

            # 3. Storm control
            recent = self._recent_new.setdefault(alert.tenant_id, deque())
            while recent and now - recent[0] > self._storm_window:
                recent.popleft()
            if len(recent) >= self._storm_threshold:
                storm = self._storm_issue.get(alert.tenant_id)
                if storm is None or now - storm.last_seen > self._storm_window:
                    storm = _Open(issue_id=self._new_issue_id(alert), last_seen=now, count=0)
                    self._storm_issue[alert.tenant_id] = storm
                storm.count += 1
                storm.last_seen = now
                return decision(DedupeActionEnum.STORM_SUPPRESSED, storm.issue_id, storm.count, False)

            # 4. New issue
            recent.append(now)
            issue_id = self._new_issue_id(alert)
            self._open[fp] = _Open(issue_id=issue_id, last_seen=now, count=1)
            return decision(DedupeActionEnum.NEW, issue_id, 1, True)
