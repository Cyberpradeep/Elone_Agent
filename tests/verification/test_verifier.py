"""Step verifier (A6): independent reads, settle time, observation window."""

from contracts.audit import AuditEventTypeEnum
from contracts.execution import EvidenceKindEnum
from contracts.verification import VerificationMethodEnum, VerificationStatusEnum
from tools.adapters.mock import MockFaultEnum

from tests.verification.conftest import L1, L2, L3, make_plan

SPOOLER = {"name": "Spooler", "target_host": "PRN-SRV-01"}
RESTART = make_plan("INC-2041", "SOP-WIN-014", ("winrm_jea", "get_service", SPOOLER, L1),
                    ("winrm_jea", "restart_service", SPOOLER, L3))


def _verify(p, plan, n):
    results = p.execute(plan)
    return p.verifier.verify(plan, plan.steps[n - 1], results[n - 1])


def test_restart_is_verified_by_a_separate_read_across_the_window(pipeline):
    p = pipeline()
    v = _verify(p, RESTART, 2)
    assert v.required and v.verified
    r = v.result
    assert r.status == VerificationStatusEnum.PASSED
    assert r.method == VerificationMethodEnum.INDEPENDENT_READ
    assert r.expected_state == {"status": "RUNNING"} and r.observed_state == {"status": "RUNNING"}
    assert len(v.evidence) == 4  # 1 + 30s window / 10s poll
    assert all(e.kind == EvidenceKindEnum.POST_STATE for e in v.evidence)
    assert r.evidence_ids == [e.evidence_id for e in v.evidence]
    # Settle 5s, then 3 polls of 10s (executor made no waits on this happy path)
    assert p.sleeps == [5.0, 10.0, 10.0, 10.0]
    reads = [c for c in p.adapters["winrm_jea"].calls if c["operation"] == "get_service"]
    assert len(reads) == 1 + 1 + 4  # step 1, executor pre-check, 4 verifier observations


def test_service_that_crashes_during_window_fails(pipeline):
    """Edge case 24: tool said success, but the service did not stay up."""
    p = pipeline()
    results = p.execute(RESTART)

    def crash_after_settle(seconds):
        p.sleeps.append(seconds)
        if seconds == 10.0:
            p.adapters["winrm_jea"].set_service_status("PRN-SRV-01", "Spooler", "STOPPED")

    p.verifier._sleep = crash_after_settle
    v = p.verifier.verify(RESTART, RESTART.steps[1], results[1])
    assert v.result.status == VerificationStatusEnum.FAILED
    assert v.result.mismatches == {"status": ("RUNNING", "STOPPED")}
    assert len(v.evidence) == 2 and not v.verified


def test_monitoring_is_preferred_as_independent_path_when_plan_has_it(pipeline):
    p = pipeline()
    plan = make_plan("INC-2043", "SOP-DB-021", ("monitoring", "check_sql", {"instance": "PROD-SQL-01"}, L1),
                     ("winrm_jea", "restart_service", {"name": "MSSQLSERVER", "target_host": "PROD-SQL-01"}, L3))
    results = p.execute(plan)
    # Monitoring still reports the instance down although the restart "succeeded"
    v = p.verifier.verify(plan, plan.steps[1], results[1])
    assert v.result.method == VerificationMethodEnum.MONITORING_QUERY
    assert v.result.status == VerificationStatusEnum.FAILED

    p.adapters["monitoring"].sql_instances["prod-sql-01"].update(reachable=True, service_status="RUNNING")
    assert p.verifier.verify(plan, plan.steps[1], results[1]).result.status == VerificationStatusEnum.PASSED


def test_backup_is_verified_when_job_eventually_succeeds(pipeline):
    p = pipeline()
    plan = make_plan("INC-2045", "SOP-BKP-003", ("backup_api", "run_backup", {"policy": "FullDaily"}, L3))
    v = _verify(p, plan, 1)
    assert v.result.status == VerificationStatusEnum.PASSED
    assert len(v.evidence) == 1  # "eventually" stops at the first match


def test_backup_job_that_never_succeeds_fails_after_window(pipeline):
    p = pipeline()
    p.adapters["backup_api"].job_outcome = "RUNNING"
    plan = make_plan("INC-2045", "SOP-BKP-003", ("backup_api", "run_backup", {"policy": "FullDaily"}, L3))
    v = _verify(p, plan, 1)
    assert v.result.status == VerificationStatusEnum.FAILED
    assert len(v.evidence) == 11  # 1 + 600s / 60s


def test_dns_flush_verified_by_resolving_the_plans_name(pipeline):
    p = pipeline()
    plan = make_plan("INC-2042", "SOP-NET-006",
                     ("winrm_jea", "nslookup", {"target_host": "WKS-0142", "target": "gateway.local"}, L1),
                     ("winrm_jea", "flush_dns", {"target_host": "WKS-0142"}, L2))
    v = _verify(p, plan, 2)
    assert v.result.status == VerificationStatusEnum.PASSED
    assert v.result.observed_state == {"resolved": True}


def test_change_with_no_usable_check_is_inconclusive_never_passed(pipeline):
    p = pipeline()
    plan = make_plan("INC-2042", "SOP-NET-006", ("winrm_jea", "flush_dns", {"target_host": "WKS-0142"}, L2))
    v = _verify(p, plan, 1)  # No nslookup step in the plan to borrow a name from
    assert v.required and v.result.status == VerificationStatusEnum.INCONCLUSIVE and not v.verified


def test_failed_read_is_inconclusive(pipeline):
    p = pipeline()
    results = p.execute(RESTART)
    p.adapters["winrm_jea"].queue_fault("get_service", MockFaultEnum.ERROR, error_code="HOST_UNREACHABLE")
    v = p.verifier.verify(RESTART, RESTART.steps[1], results[1])
    assert v.result.status == VerificationStatusEnum.INCONCLUSIVE
    assert "HOST_UNREACHABLE" in v.result.summary


def test_read_only_notification_and_unfinished_steps_need_no_verification(pipeline):
    p = pipeline()
    plan = make_plan("INC-2043", "SOP-DB-021",
                     ("monitoring", "check_sql", {"instance": "PROD-SQL-01"}, L1),
                     ("pagerduty", "trigger_page", {"service_id": "PSQL001", "summary": "SQL down",
                                                    "severity": "critical", "dedup_key": "INC-2043"}, L2),
                     ("winrm_jea", "restart_service", {"name": "NoSuchSvc", "target_host": "PROD-SQL-01"}, L3))
    results = p.execute(plan)
    checks = [p.verifier.verify(plan, s, r) for s, r in zip(plan.steps, results)]
    assert [c.required for c in checks] == [False, False, False]
    assert all(c.verified for c in checks)
    assert "Read-only" in checks[0].reason and "PagerDuty" in checks[1].reason and "FAILED" in checks[2].reason


def test_verification_is_audited(pipeline):
    p = pipeline()
    _verify(p, RESTART, 2)
    types = [e.event_type for e in p.audit.events]
    assert types.count(AuditEventTypeEnum.STEP_VERIFIED) == 1
    assert p.audit.verify_chain()


def test_audit_down_makes_verification_inconclusive(pipeline):
    p = pipeline()
    results = p.execute(RESTART)
    p.audit.available = False
    v = p.verifier.verify(RESTART, RESTART.steps[1], results[1])
    assert v.result.status == VerificationStatusEnum.INCONCLUSIVE
    assert v.evidence == []  # No read without audit
