"""Live Event Contract (B8, shared with the console).

EngineEvent is one line of the console's live terminal: which agent did what,
with status, duration, retry count and evidence ID. Events are built from
audit events, so the terminal shows exactly what the audit log recorded.
Messages are composed from fixed fields only, never from raw tool output.
"""

from datetime import datetime
from enum import Enum
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field

from contracts.execution import ISSUE_ID_PATTERN


class EventStatusEnum(str, Enum):
    STARTED = "STARTED"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    WARNING = "WARNING"
    INFO = "INFO"


class EngineEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    event_id: str = Field(..., min_length=3, max_length=64, description="Source audit event ID")
    tenant_id: str = Field(..., min_length=3, max_length=64)
    issue_id: str = Field(..., pattern=ISSUE_ID_PATTERN)
    agent: str = Field(..., min_length=2, max_length=64)
    event_type: str = Field(..., min_length=3, max_length=64)
    status: EventStatusEnum
    message: str = Field(..., max_length=500)
    step_number: Optional[int] = Field(default=None, ge=1)
    duration_ms: Optional[int] = Field(default=None, ge=0)
    retry: Optional[int] = Field(default=None, ge=0)
    evidence_id: Optional[str] = None
    timestamp: datetime


class StreamEvent(BaseModel):
    """An EngineEvent with its position in the live stream (the SSE `id`)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int = Field(..., ge=1)
    event: EngineEvent
