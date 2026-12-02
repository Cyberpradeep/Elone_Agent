"""Evidence Store (B7).

Keeps every Evidence record a run produces, append-only. Content is stored
with its SHA-256; reading it back re-checks the hash, so altered evidence is
detected (EvidenceTamperedError). Storing the same evidence twice is a no-op;
storing different content under an existing ID is refused.
"""

import json
import sqlite3
from datetime import datetime
from typing import Iterable, List, Optional

from pydantic import ValidationError

from contracts.canonical import to_canonical_json
from contracts.execution import Evidence, StepExecutionResult
from contracts.verification import StepVerification
from audit.db import AuditDatabase
from audit.store import AuditUnavailableError

COLUMNS = ("evidence_id, tenant_id, issue_id, step_number, invocation_id, kind, content, content_sha256, "
           "truncated, captured_at")


class EvidenceConflictError(Exception):
    """A different piece of evidence already exists under this ID."""


class EvidenceTamperedError(Exception):
    """Stored evidence no longer matches its hash."""


class EvidenceStore:
    def __init__(self, db: AuditDatabase):
        self.db = db

    def put(self, evidence: Evidence) -> None:
        try:
            with self.db.transaction() as conn:
                existing = conn.execute("SELECT content_sha256, tenant_id FROM evidence WHERE evidence_id = ?",
                                        (evidence.evidence_id,)).fetchone()
                if existing:
                    if existing != (evidence.content_sha256, evidence.tenant_id):
                        raise EvidenceConflictError(f"{evidence.evidence_id} already holds different evidence")
                    return
                conn.execute(
                    f"INSERT INTO evidence ({COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (evidence.evidence_id, evidence.tenant_id, evidence.issue_id, evidence.step_number,
                     evidence.invocation_id, evidence.kind.value, to_canonical_json(evidence.content),
                     evidence.content_sha256, int(evidence.truncated), evidence.captured_at.isoformat()),
                )
        except sqlite3.Error as e:
            raise AuditUnavailableError(f"Evidence store write failed ({type(e).__name__})") from e

    def put_many(self, items: Iterable[Evidence]) -> int:
        count = 0
        for item in items:
            self.put(item)
            count += 1
        return count

    @staticmethod
    def _row_to_evidence(row: tuple) -> Evidence:
        (evidence_id, tenant_id, issue_id, step, invocation_id, kind, content, sha, truncated, captured_at) = row
        try:
            return Evidence(
                evidence_id=evidence_id,
                tenant_id=tenant_id,
                issue_id=issue_id,
                step_number=step,
                invocation_id=invocation_id,
                kind=kind,
                content=json.loads(content),
                content_sha256=sha,
                truncated=bool(truncated),
                captured_at=datetime.fromisoformat(captured_at),
            )
        except ValidationError as e:
            raise EvidenceTamperedError(f"Evidence {evidence_id} failed its integrity check") from e

    def get(self, evidence_id: str, tenant_id: str) -> Optional[Evidence]:
        rows = self.db.query(f"SELECT {COLUMNS} FROM evidence WHERE evidence_id = ? AND tenant_id = ?",
                             (evidence_id, tenant_id))
        return self._row_to_evidence(rows[0]) if rows else None

    def for_issue(self, tenant_id: str, issue_id: str) -> List[Evidence]:
        rows = self.db.query(
            f"SELECT {COLUMNS} FROM evidence WHERE tenant_id = ? AND issue_id = ? ORDER BY step_number, captured_at",
            (tenant_id, issue_id),
        )
        return [self._row_to_evidence(row) for row in rows]

    def missing(self, tenant_id: str, evidence_ids: Iterable[str]) -> List[str]:
        """IDs that are referenced but not stored for this tenant."""
        wanted = list(dict.fromkeys(evidence_ids))
        if not wanted:
            return []
        placeholders = ",".join("?" for _ in wanted)
        rows = self.db.query(
            f"SELECT evidence_id FROM evidence WHERE tenant_id = ? AND evidence_id IN ({placeholders})",
            (tenant_id, *wanted),
        )
        found = {row[0] for row in rows}
        return [eid for eid in wanted if eid not in found]


def store_run_evidence(store: EvidenceStore, results: Iterable[StepExecutionResult],
                       verifications: Iterable[StepVerification] = ()) -> int:
    """Persist all evidence from executor results and verifications. Returns how many records were written."""
    items = [e for r in results for e in r.evidence] + [e for v in verifications for e in v.evidence]
    return store.put_many(items)
