"""Run report generator and 'no audit, no action' failure drills with the durable store."""

import json

from contracts.audit import AuditEventTypeEnum
from contracts.execution import StepStatusEnum
from tools.adapters.mock import MockFaultEnum

from tests.audit.conftest import L1, L2, L3, TENANT, make_plan

SPOOLER = {"name": "Spooler", "target_host": "PRN-SRV-01"}
INC_2041 = make_plan(
    "INC-2041", "SOP-WIN-014",
    ("Check spooler status", "winrm_jea", "get_service", SPOOLER, L1),
    ("Restart spooler", "winrm_jea", "restart_service", SPOOLER, L3),
    ("Update ticket", "servicenow", "add_work_note", {"incident_number": "INC-2041", "note": "Restarted"}, L2),
)


def _report(pipeline, run):
    return pipeline.reports.build(run.outcome, run.plan, run.results, run.verifications, run.summary.text,
                                  run.summary.generated_by)


def test_report_for_successful_run(pipeline):
    pipeline.adapters["winrm_jea"].queue_fault("restart_service", MockFaultEnum.TIMEOUT_AFTER_APPLY)
    run = pipeline.run(INC_2041)
    report = _report(pipeline, run)
    assert report.final_status == "SUCCESS"
    assert report.integrity_ok and report.audit_events > 0
    assert [s.status for s in report.steps] == ["SUCCEEDED", "SUCCEEDED", "SUCCEEDED"]
    assert [s.verification for s in report.steps] == ["NOT_REQUIRED", "PASSED", "NOT_REQUIRED"]
    restart = report.steps[1]
    assert {e.kind for e in restart.evidence} == {"PRE_STATE", "ERROR", "POST_STATE"}
    assert report.sop_id == "SOP-WIN-014" and report.plan_hash == INC_2041.plan_hash


def test_report_markdown_has_every_section(pipeline):
    run = pipeline.run(INC_2041)
    md = pipeline.reports.to_markdown(_report(pipeline, run))
    for heading in ("# Run report: INC-2041", "## Summary", "## Next action", "## Steps", "## Approvals",
                    "## Integrity"):
        assert heading in md
    assert "Audit chain: valid" in md and "WARNING" not in md


def test_failed_run_report_lists_reasons(pipeline):
    pipeline.adapters["backup_api"].queue_fault("run_backup", MockFaultEnum.ERROR, times=4,
                                                error_code="BACKUP_JOB_FAILED")
    plan = make_plan("INC-2045", "SOP-BKP-003", ("Start backup", "backup_api", "run_backup", {"policy": "FullDaily"}, L3))
    report = _report(pipeline, pipeline.run(plan))
    assert report.final_status == "FAILED" and report.escalate
    assert report.steps[0].attempts == 4 and report.steps[0].error_code == "RETRIES_EXHAUSTED"
    # Underscores are Markdown-escaped; they render as STEP_1_FAILED:RETRIES_EXHAUSTED
    assert r"STEP\_1\_FAILED:RETRIES\_EXHAUSTED" in pipeline.reports.to_markdown(report)


def test_report_warns_when_audit_chain_was_tampered(pipeline):
    run = pipeline.run(INC_2041)
    db = pipeline.stores.db
    db.query("DROP TRIGGER audit_events_no_update")
    db.query("UPDATE audit_events SET payload = ? WHERE sequence_number = 2", (json.dumps({"forged": True}),))
    report = _report(pipeline, run)
    assert not report.audit_chain_valid and not report.integrity_ok
    assert "WARNING: audit chain is broken" in pipeline.reports.to_markdown(report)


def test_report_warns_about_missing_evidence(pipeline):
    run = pipeline.run(INC_2041)
    pipeline.stores.db.query("DROP TRIGGER evidence_no_delete")
    pipeline.stores.db.query("DELETE FROM evidence WHERE step_number = 2")
    report = _report(pipeline, run)
    assert not report.evidence_complete and report.missing_evidence
    assert "evidence records are missing" in pipeline.reports.to_markdown(report)


def test_report_lists_approval_events(pipeline):
    pipeline.stores.audit.record(AuditEventTypeEnum.APPROVAL_GRANTED, "INC-2041", TENANT, "approver.one",
                                 {"plan_hash": INC_2041.plan_hash, "risk_level": 3})
    report = _report(pipeline, pipeline.run(INC_2041))
    assert [(a.event_type, a.actor) for a in report.approvals] == [("APPROVAL_GRANTED", "approver.one")]


def test_markdown_escapes_untrusted_step_titles(pipeline):
    plan = make_plan("INC-2041", "SOP-WIN-014",
                     ("Check | <script>alert(1)</script> `x`", "winrm_jea", "get_service", SPOOLER, L1))
    md = pipeline.reports.to_markdown(_report(pipeline, pipeline.run(plan)))
    assert "<script>" not in md and "\\|" in md


# --- failure drills: the durable audit store goes down ---


def test_drill_audit_store_down_before_run_means_nothing_runs(pipeline):
    """Edge case 23 against the real store: no audit, no action."""
    pipeline.stores.db.close()
    from agents.a5_execution import StepContext
    from agents.a3_discovery import ToolDiscovery, InMemoryLockManager, synthetic_pilot_cmdb
    from tools.adapters.mock import build_mock_registry

    registry, adapters = build_mock_registry()
    pipeline.executor.registry = registry
    discovery = ToolDiscovery(registry, synthetic_pilot_cmdb(TENANT), pipeline.executor.locks)
    report = discovery.discover(INC_2041, TENANT)
    lease = discovery.acquire_locks(report, "run-1")[0]
    ctx = StepContext(issue_id="INC-2041", tenant_id=TENANT, plan_hash=INC_2041.plan_hash, run_id="run-1",
                      step=INC_2041.steps[1], discovery=report.steps[1], lease=lease)
    result = pipeline.executor.execute_step(ctx)
    assert (result.status, result.error_code) == (StepStatusEnum.BLOCKED, "AUDIT_UNAVAILABLE")
    assert adapters["winrm_jea"].calls == []


def test_drill_audit_store_fails_mid_step(pipeline):
    """The store accepts the start and intent events, then fails: the step must not claim success."""
    db = pipeline.stores.db
    original = pipeline.stores.audit.record
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 3:  # STEP_STARTED, intent ok; result write fails
            db.query("CREATE TRIGGER drill BEFORE INSERT ON audit_events BEGIN SELECT RAISE(ABORT, 'disk'); END;")
        return original(*args, **kwargs)

    pipeline.stores.audit.record = flaky
    plan = make_plan("INC-2041", "SOP-WIN-014", ("Check spooler", "winrm_jea", "get_service", SPOOLER, L1))
    run = pipeline.run(plan)
    assert (run.results[0].status, run.results[0].error_code) == (StepStatusEnum.OUTCOME_UNKNOWN, "AUDIT_UNAVAILABLE")
    assert run.outcome.final_status.value == "NEEDS_HUMAN_INTERVENTION"
