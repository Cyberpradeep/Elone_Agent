"""Services behind the console's Track B screens (B10).

ConsoleServices bundles what the issue list, live terminal, agent monitor,
Tools tab and Audit tab read. The app configures it once at start-up;
routes receive it through a FastAPI dependency (overridable in tests).

IssueBoard holds one summary per issue for the issue list, state strip and
result popup. The orchestrator updates it as runs progress.
"""

import threading
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from audit.evidence_store import EvidenceStore
from audit.store import SqliteAuditStore
from contracts.execution import ISSUE_ID_PATTERN
from contracts.verification import RunOutcome
from events.telemetry import TelemetryCollector
from tools.registry.registry import ToolRegistry


class IssueSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    issue_id: str = Field(..., pattern=ISSUE_ID_PATTERN)
    tenant_id: str = Field(..., min_length=3, max_length=64)
    title: str = Field(..., min_length=1, max_length=200)
    priority: str = Field(..., pattern=r"^P[1-4]$")
    sop_id: Optional[str] = None
    mode: Optional[str] = None
    state: str = "RECEIVED"
    steps_total: int = Field(default=0, ge=0)
    steps_done: int = Field(default=0, ge=0)
    final_status: Optional[str] = None
    next_action: Optional[str] = None
    reasons: List[str] = Field(default_factory=list)
    updated_at: datetime = Field(default_factory=datetime.utcnow)


class IssueBoard:
    def __init__(self):
        self._issues: Dict[Tuple[str, str], IssueSummary] = {}
        self._lock = threading.Lock()

    def upsert(self, summary: IssueSummary) -> IssueSummary:
        with self._lock:
            self._issues[(summary.tenant_id, summary.issue_id)] = summary
            return summary

    def update(self, tenant_id: str, issue_id: str, **changes) -> IssueSummary:
        with self._lock:
            current = self._issues[(tenant_id, issue_id)]
            updated = IssueSummary.model_validate(
                {**current.model_dump(), **changes, "updated_at": datetime.utcnow()}
            )
            self._issues[(tenant_id, issue_id)] = updated
            return updated

    def set_outcome(self, outcome: RunOutcome, state: str) -> IssueSummary:
        return self.update(outcome.tenant_id, outcome.issue_id, state=state, final_status=outcome.final_status.value,
                           next_action=outcome.next_action, reasons=list(outcome.reasons))

    def get(self, tenant_id: str, issue_id: str) -> Optional[IssueSummary]:
        with self._lock:
            return self._issues.get((tenant_id, issue_id))

    def list(self, tenant_id: str) -> List[IssueSummary]:
        with self._lock:
            rows = [s for (t, _), s in self._issues.items() if t == tenant_id]
        return sorted(rows, key=lambda s: s.issue_id)


class ConsoleServices:
    def __init__(self, registry: ToolRegistry, audit_store: SqliteAuditStore, evidence_store: EvidenceStore,
                 telemetry: TelemetryCollector, issues: IssueBoard):
        self.registry = registry
        self.audit_store = audit_store
        self.evidence_store = evidence_store
        self.telemetry = telemetry
        self.issues = issues


_services: Optional[ConsoleServices] = None


def configure_console_services(services: Optional[ConsoleServices]) -> None:
    global _services
    _services = services


def get_console_services() -> ConsoleServices:
    if _services is None:
        raise HTTPException(status_code=503, detail="CONSOLE_NOT_CONFIGURED")
    return _services
