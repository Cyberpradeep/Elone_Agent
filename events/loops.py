"""Loop Limits (B8).

Two guards against the engine going round in circles:

1. Remediation loop (edge case 35): the same SOP run against the same target
   too many times in a window means the fix is not holding. Further automated
   runs are refused and the issue goes to a human.
2. Event loop: a single run producing an abnormal number of events (an agent
   or retry loop gone wrong) is cut off.
"""

import threading
from collections import deque
from datetime import datetime, timedelta
from typing import Callable, Deque, Dict, Optional, Tuple

from pydantic import BaseModel, ConfigDict


class LoopDecision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    allowed: bool
    count: int
    limit: int
    reason: Optional[str] = None


class LoopGuard:
    def __init__(
        self,
        max_runs_per_target: int = 3,
        run_window_seconds: int = 3600,
        max_events_per_run: int = 500,
        clock: Callable[[], datetime] = datetime.utcnow,
    ):
        self.max_runs = max_runs_per_target
        self.run_window = timedelta(seconds=run_window_seconds)
        self.max_events = max_events_per_run
        self._clock = clock
        self._runs: Dict[Tuple[str, str, str], Deque[datetime]] = {}
        self._events: Dict[Tuple[str, str], int] = {}
        self._lock = threading.Lock()

    def _recent_runs(self, key: Tuple[str, str, str], now: datetime) -> Deque[datetime]:
        runs = self._runs.setdefault(key, deque())
        while runs and now - runs[0] > self.run_window:
            runs.popleft()
        return runs

    def check_run(self, tenant_id: str, target: str, sop_id: str) -> LoopDecision:
        """May another automated run of sop_id start against target?"""
        with self._lock:
            runs = self._recent_runs((tenant_id, target.lower(), sop_id), self._clock())
            if len(runs) >= self.max_runs:
                return LoopDecision(allowed=False, count=len(runs), limit=self.max_runs,
                                    reason=f"REMEDIATION_LOOP: {sop_id} already ran {len(runs)} times on "
                                           f"{target} in the last {int(self.run_window.total_seconds())}s")
            return LoopDecision(allowed=True, count=len(runs), limit=self.max_runs)

    def record_run(self, tenant_id: str, target: str, sop_id: str) -> None:
        with self._lock:
            now = self._clock()
            self._recent_runs((tenant_id, target.lower(), sop_id), now).append(now)

    def count_event(self, tenant_id: str, issue_id: str) -> LoopDecision:
        """Call once per event a run emits. Refuses once the run exceeds its event budget."""
        with self._lock:
            key = (tenant_id, issue_id)
            self._events[key] = self._events.get(key, 0) + 1
            count = self._events[key]
        if count > self.max_events:
            return LoopDecision(allowed=False, count=count, limit=self.max_events,
                                reason=f"EVENT_LOOP: run {issue_id} emitted {count} events (limit {self.max_events})")
        return LoopDecision(allowed=True, count=count, limit=self.max_events)

    def reset_run(self, tenant_id: str, issue_id: str) -> None:
        with self._lock:
            self._events.pop((tenant_id, issue_id), None)
