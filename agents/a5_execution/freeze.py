"""Change Freeze Calendar (A5, edge case 33).

During a freeze window no state-changing step may run against a target in a
frozen environment. Read-only steps still run, and steps with no host target
(ServiceNow notes, PagerDuty pages) are not frozen, so the engine can still
diagnose and escalate.
"""

import threading
from datetime import datetime
from typing import Iterable, List, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from contracts.policy import EnvironmentEnum


class FreezeWindow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(..., min_length=3, max_length=100)
    start: datetime
    end: datetime
    environments: List[EnvironmentEnum] = Field(default_factory=list, description="Empty means every environment")
    tenant_id: Optional[str] = Field(default=None, description="None means every tenant")
    reason: str = Field(..., min_length=3, max_length=500)

    @model_validator(mode="after")
    def _end_after_start(self) -> "FreezeWindow":
        if self.end <= self.start:
            raise ValueError("Freeze window must end after it starts")
        return self

    def applies(self, tenant_id: str, environment: EnvironmentEnum, now: datetime) -> bool:
        return (
            self.start <= now < self.end
            and (self.tenant_id is None or self.tenant_id == tenant_id)
            and (not self.environments or environment in self.environments)
        )


class ChangeFreezeCalendar:
    def __init__(self, windows: Iterable[FreezeWindow] = ()):
        self._windows: List[FreezeWindow] = list(windows)
        self._lock = threading.Lock()

    def add(self, window: FreezeWindow) -> None:
        with self._lock:
            self._windows.append(window)

    def active_freeze(
        self, tenant_id: str, environment: Optional[EnvironmentEnum], now: Optional[datetime] = None
    ) -> Optional[FreezeWindow]:
        """The freeze window blocking changes to this environment now, if any."""
        if environment is None:
            return None
        now = now or datetime.utcnow()
        with self._lock:
            for window in self._windows:
                if window.applies(tenant_id, environment, now):
                    return window
        return None
