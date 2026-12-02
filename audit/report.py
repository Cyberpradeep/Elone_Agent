"""Run Report Generator (B7).

One human-readable record per run, for the console's Report tab and for
auditors: final status, summary, next action, every step with its attempts,
verification and evidence, approvals, and the result of re-checking the
audit chain and the stored evidence.

The report re-verifies everything it shows. A broken audit chain or missing
evidence is stated at the top of the report; it is never hidden.
"""

from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

from contracts.audit import AuditEventTypeEnum
from contracts.execution import StepExecutionResult
from contracts.plan import ExecutionPlan
from contracts.verification import RunOutcome, StepVerification
from audit.evidence_store import EvidenceStore
from audit.store import SqliteAuditStore

APPROVAL_EVENTS = {
    AuditEventTypeEnum.APPROVAL_REQUESTED,
    AuditEventTypeEnum.APPROVAL_GRANTED,
    AuditEventTypeEnum.APPROVAL_REJECTED,
}


class EvidenceRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    evidence_id: str
    kind: str
    captured_at: datetime


class StepReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    step_number: int
    title: str
    action: str
    risk_level: int
    status: str
    attempts: int
    error_code: Optional[str] = None
    message: str = ""
    verification: str
    verification_summary: Optional[str] = None
    evidence: List[EvidenceRef] = Field(default_factory=list)


class ApprovalEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    event_type: str
    actor: str
    at: datetime
    details: Dict[str, Any] = Field(default_factory=dict)


class RunReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    issue_id: str
    tenant_id: str
    sop_id: Optional[str] = None
    sop_version: Optional[str] = None
    plan_hash: Optional[str] = None
    final_status: str
    summary: str
    summary_source: str
    next_action: str
    escalate: bool
    reasons: List[str]
    steps: List[StepReport]
    approvals: List[ApprovalEntry]
    audit_events: int
    audit_chain_valid: bool
    audit_chain_problem: Optional[str] = None
    audit_head_hash: Optional[str] = None
    evidence_complete: bool
    missing_evidence: List[str] = Field(default_factory=list)
    generated_at: datetime = Field(default_factory=datetime.utcnow)

    @property
    def integrity_ok(self) -> bool:
        return self.audit_chain_valid and self.evidence_complete


def _cell(value: Any) -> str:
    """Make text safe inside a Markdown table cell."""
    text = str(value if value is not None else "")
    for ch in ("\\", "|", "`", "*", "_", "<", ">", "[", "]"):
        text = text.replace(ch, "\\" + ch)
    return " ".join(text.split())


class ReportGenerator:
    def __init__(self, audit_store: SqliteAuditStore, evidence_store: EvidenceStore):
        self.audit_store = audit_store
        self.evidence_store = evidence_store

    def build(
        self,
        outcome: RunOutcome,
        plan: Optional[ExecutionPlan],
        results: List[StepExecutionResult],
        verifications: List[StepVerification],
        summary_text: str,
        summary_source: str = "template",
    ) -> RunReport:
        tenant, issue = outcome.tenant_id, outcome.issue_id
        by_result = {r.step_number: r for r in results}
        by_check = {v.step_number: v for v in verifications}

        steps: List[StepReport] = []
        for step in plan.steps if plan else []:
            result, check = by_result.get(step.step_number), by_check.get(step.step_number)
            evidence = (result.evidence if result else []) + (check.evidence if check else [])
            if check is None:
                verification, verification_summary = "NONE", None
            elif check.result is None:
                verification, verification_summary = "NOT_REQUIRED", check.reason
            else:
                verification, verification_summary = check.result.status.value, check.result.summary
            steps.append(StepReport(
                step_number=step.step_number,
                title=step.title,
                action=f"{step.tool_name}.{step.operation}",
                risk_level=int(step.risk_level),
                status=result.status.value if result else "NOT_RUN",
                attempts=result.attempts if result else 0,
                error_code=result.error_code if result else None,
                message=result.message if result else "",
                verification=verification,
                verification_summary=verification_summary,
                evidence=[EvidenceRef(evidence_id=e.evidence_id, kind=e.kind.value, captured_at=e.captured_at)
                          for e in evidence],
            ))

        events = self.audit_store.events(tenant, issue)
        chain = self.audit_store.verify_chain(tenant, issue)
        approvals = [
            ApprovalEntry(event_type=e.event_type.value, actor=e.actor, at=e.timestamp, details=dict(e.payload))
            for e in events if e.event_type in APPROVAL_EVENTS
        ]
        referenced = list(outcome.evidence_ids) + [ref.evidence_id for s in steps for ref in s.evidence]
        missing = self.evidence_store.missing(tenant, referenced)

        return RunReport(
            issue_id=issue,
            tenant_id=tenant,
            sop_id=plan.sop.sop_id if plan else None,
            sop_version=plan.sop.version if plan else None,
            plan_hash=outcome.plan_hash,
            final_status=outcome.final_status.value,
            summary=summary_text,
            summary_source=summary_source,
            next_action=outcome.next_action,
            escalate=outcome.escalate,
            reasons=list(outcome.reasons),
            steps=steps,
            approvals=approvals,
            audit_events=chain.events_checked,
            audit_chain_valid=chain.valid,
            audit_chain_problem=chain.reason,
            audit_head_hash=chain.head_hash,
            evidence_complete=not missing,
            missing_evidence=missing,
        )

    @staticmethod
    def to_markdown(report: RunReport) -> str:
        lines: List[str] = [f"# Run report: {_cell(report.issue_id)}", ""]
        if not report.audit_chain_valid:
            lines += [f"> **WARNING: audit chain is broken.** {_cell(report.audit_chain_problem)}", ""]
        if not report.evidence_complete:
            lines += [f"> **WARNING: {len(report.missing_evidence)} evidence records are missing.**", ""]

        lines += [
            f"**Final status:** {_cell(report.final_status)}  ",
            f"**SOP:** {_cell(report.sop_id or 'none')} {_cell(report.sop_version or '')}  ",
            f"**Plan hash:** {_cell(report.plan_hash or 'none')}  ",
            f"**Escalated:** {'yes' if report.escalate else 'no'}",
            "",
            "## Summary",
            "",
            f"{_cell(report.summary)} _({_cell(report.summary_source)})_",
            "",
            "## Next action",
            "",
            _cell(report.next_action),
            "",
        ]
        if report.reasons:
            lines += ["## Reasons", ""] + [f"- {_cell(r)}" for r in report.reasons] + [""]

        lines += ["## Steps", "", "| # | Step | Action | Risk | Status | Attempts | Verification | Evidence |",
                  "|---|---|---|---|---|---|---|---|"]
        for s in report.steps:
            evidence = ", ".join(f"{e.evidence_id} ({e.kind})" for e in s.evidence) or "none"
            lines.append(f"| {s.step_number} | {_cell(s.title)} | {_cell(s.action)} | L{s.risk_level} | "
                         f"{_cell(s.status)}{' ' + _cell(s.error_code) if s.error_code else ''} | {s.attempts} | "
                         f"{_cell(s.verification)} | {_cell(evidence)} |")
        lines.append("")

        lines += ["## Approvals", ""]
        if report.approvals:
            lines += [f"- {_cell(a.at.isoformat())}: {_cell(a.event_type)} by {_cell(a.actor)}" for a in report.approvals]
        else:
            lines.append("No approval events recorded.")
        lines += [
            "",
            "## Integrity",
            "",
            f"- Audit events: {report.audit_events}",
            f"- Audit chain: {'valid' if report.audit_chain_valid else 'BROKEN'}",
            f"- Chain head: {_cell(report.audit_head_hash or 'none')}",
            f"- Evidence: {'complete' if report.evidence_complete else 'INCOMPLETE'}",
            f"- Generated: {report.generated_at.isoformat()}",
            "",
        ]
        return "\n".join(lines)
