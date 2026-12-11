"""Console API for the Track B screens: auth, tenant isolation and data."""

import pytest
from fastapi.testclient import TestClient

from api import create_api_app
from api.auth import AuthenticatedUser, create_access_token
from api.console_services import ConsoleServices, IssueBoard, IssueSummary, configure_console_services
from api.routes_plans import GLOBAL_PLAN_REGISTRY
from audit import AuditDatabase, EvidenceStore, SqliteAuditStore
from contracts.audit import AuditEventTypeEnum
from contracts.execution import Evidence, EvidenceKindEnum
from contracts.plan import ExecutionPlan, ExecutionStep
from contracts.policy import RiskLevelEnum
from contracts.verification import FinalStatusEnum, RunOutcome
from events.telemetry import TelemetryCollector
from hub_client.mock_hub import MockHubService
from tools.adapters.mock import build_mock_registry

TENANT = "tenant-northwind"


@pytest.fixture
def console():
    db = AuditDatabase()
    registry, adapters = build_mock_registry(exclude=("winrm_jea",))
    services = ConsoleServices(registry, SqliteAuditStore(db), EvidenceStore(db), TelemetryCollector(), IssueBoard())
    services.issues.upsert(IssueSummary(issue_id="INC-2043", tenant_id=TENANT, title="SQL server down",
                                        priority="P1", sop_id="SOP-DB-021", state="EXECUTING", steps_total=2))
    services.issues.upsert(IssueSummary(issue_id="INC-3001", tenant_id="tenant-other", title="Other tenant",
                                        priority="P3"))
    configure_console_services(services)
    GLOBAL_PLAN_REGISTRY.clear()
    yield TestClient(create_api_app()), services
    configure_console_services(None)
    GLOBAL_PLAN_REGISTRY.clear()


def _auth(tenant=TENANT):
    token = create_access_token(AuthenticatedUser(user_id="operator.one", tenant_id=tenant, roles=["operator"]))
    return {"Authorization": f"Bearer {token}"}


ROUTES = [
    ("get", "/api/v1/issues"),
    ("get", "/api/v1/issues/INC-2043"),
    ("get", "/api/v1/tools"),
    ("get", "/api/v1/tools/required/INC-2043"),
    ("get", "/api/v1/audit/INC-2043/events"),
    ("post", "/api/v1/audit/INC-2043/verify"),
    ("get", "/api/v1/monitor/INC-2043/agents"),
    ("get", "/api/v1/evidence/EVD-0123456789ab"),
]


@pytest.mark.parametrize("method,url", ROUTES)
def test_every_console_route_requires_login(console, method, url):
    client, _ = console
    assert getattr(client, method)(url).status_code == 401


@pytest.mark.parametrize("method,url", [r for r in ROUTES if "INC-2043" in r[1]])
def test_other_tenants_cannot_see_the_issue(console, method, url):
    client, _ = console
    assert getattr(client, method)(url, headers=_auth("tenant-other")).status_code == 404


def test_issue_list_is_tenant_scoped(console):
    client, _ = console
    issues = client.get("/api/v1/issues", headers=_auth()).json()
    assert [i["issue_id"] for i in issues] == ["INC-2043"]
    assert issues[0]["priority"] == "P1" and issues[0]["state"] == "EXECUTING"


def test_unconfigured_console_answers_503(console):
    client, _ = console
    configure_console_services(None)
    assert client.get("/api/v1/issues", headers=_auth()).status_code == 503


def test_bad_issue_id_is_rejected(console):
    client, _ = console
    assert client.get("/api/v1/issues/DROP-TABLE", headers=_auth()).status_code == 422


def test_tools_tab_shows_registry_and_required_tools(console):
    client, _ = console
    registry_rows = client.get("/api/v1/tools", headers=_auth()).json()
    assert {r["tool_name"]: r["installed"] for r in registry_rows}["winrm_jea"] is False

    sop = MockHubService().get_sop_version("SOP-DB-021", "1.0.0").sop
    plan = ExecutionPlan.create(issue_id="INC-2043", sop=sop, steps=[
        ExecutionStep(step_number=1, title="Check SQL", tool_name="monitoring", operation="check_sql",
                      parameters={"instance": "PROD-SQL-01"}),
        ExecutionStep(step_number=2, title="Restart SQL", tool_name="winrm_jea", operation="restart_service",
                      parameters={"name": "MSSQLSERVER", "target_host": "PROD-SQL-01"},
                      risk_level=RiskLevelEnum.LEVEL_3_HIGH_MUTATION),
    ])
    GLOBAL_PLAN_REGISTRY.register_plan("INC-2043", plan, TENANT, "requester.one")
    required = client.get("/api/v1/tools/required/INC-2043", headers=_auth()).json()
    assert [(r["tool_name"], r["status"]) for r in required] == [("monitoring", "AVAILABLE"),
                                                                ("winrm_jea", "TOOL_MISSING")]


def test_required_tools_empty_without_plan(console):
    client, _ = console
    assert client.get("/api/v1/tools/required/INC-2043", headers=_auth()).json() == []


def test_audit_tab_events_and_verify_chain(console):
    client, services = console
    for _ in range(3):
        services.audit_store.record(AuditEventTypeEnum.STEP_STARTED, "INC-2043", TENANT, "a5_executor",
                                    {"step_number": 1, "password": "x"})
    events = client.get("/api/v1/audit/INC-2043/events", headers=_auth()).json()
    assert [e["sequence_number"] for e in events] == [1, 2, 3]
    assert events[0]["payload"]["password"] == "[REDACTED]"
    check = client.post("/api/v1/audit/INC-2043/verify", headers=_auth()).json()
    assert check["valid"] is True and check["events_checked"] == 3


def test_audit_verify_reports_tampering(console):
    client, services = console
    for _ in range(2):
        services.audit_store.record(AuditEventTypeEnum.STEP_STARTED, "INC-2043", TENANT, "a5_executor", {})
    services.audit_store.db.query("DROP TRIGGER audit_events_no_update")
    services.audit_store.db.query("UPDATE audit_events SET actor = 'forged' WHERE sequence_number = 2")
    check = client.post("/api/v1/audit/INC-2043/verify", headers=_auth()).json()
    assert check["valid"] is False and check["first_bad_sequence"] == 2


def test_agent_monitor(console):
    client, services = console
    services.telemetry.record_call(TENANT, "INC-2043", "a2_planning", latency_ms=120, tokens_in=500, tokens_out=50)
    data = client.get("/api/v1/monitor/INC-2043/agents", headers=_auth()).json()
    assert data["agents"][0]["agent"] == "a2_planning" and data["agents"][0]["latency_ms_avg"] == 120
    assert data["totals"]["tokens_in"] == 500


def test_evidence_is_tenant_scoped(console):
    client, services = console
    ev = Evidence.create(issue_id="INC-2043", tenant_id=TENANT, step_number=1, kind=EvidenceKindEnum.TOOL_OUTPUT,
                         content={"reachable": False})
    services.evidence_store.put(ev)
    assert client.get(f"/api/v1/evidence/{ev.evidence_id}", headers=_auth()).json()["content"] == {"reachable": False}
    assert client.get(f"/api/v1/evidence/{ev.evidence_id}", headers=_auth("tenant-other")).status_code == 404


def test_issue_board_records_outcome():
    board = IssueBoard()
    board.upsert(IssueSummary(issue_id="INC-2045", tenant_id=TENANT, title="Backup failed", priority="P2"))
    outcome = RunOutcome(issue_id="INC-2045", tenant_id=TENANT, final_status=FinalStatusEnum.FAILED,
                         reasons=["STEP_2_FAILED:RETRIES_EXHAUSTED"], next_action="Escalate", escalate=True,
                         steps_total=2, steps_succeeded=1, steps_verified=1)
    summary = board.set_outcome(outcome, state="NEEDS_HUMAN")
    assert (summary.final_status, summary.state, summary.reasons) == ("FAILED", "NEEDS_HUMAN",
                                                                      ["STEP_2_FAILED:RETRIES_EXHAUSTED"])


def test_recovered_run_report_preserves_human_intervention_status(tmp_path, monkeypatch):
    from api.routes_controls import configure_engine_runtime
    from orchestrator.runtime import EngineRuntime

    db = AuditDatabase(str(tmp_path / "recovery.sqlite"))
    audit = SqliteAuditStore(db)
    audit.record(AuditEventTypeEnum.ISSUE_RECEIVED, "INC-9012", TENANT, "a1_intake", {"priority": "P2"})
    audit.record(AuditEventTypeEnum.PLAN_GENERATED, "INC-9012", TENANT, "a2_planner", {
        "sop_id": "SOP-WIN-014", "steps_total": 2,
    })
    audit.record(AuditEventTypeEnum.STEP_STARTED, "INC-9012", TENANT, "a5_executor", {
        "run_id": "interrupted-run", "step_number": 1, "tool": "winrm_jea", "operation": "restart_service",
    })
    audit.record(AuditEventTypeEnum.TOOL_INVOKED, "INC-9012", TENANT, "a5_executor", {
        "run_id": "interrupted-run", "step_number": 1, "phase": "intent",
    })
    audit.record(AuditEventTypeEnum.STEP_FINISHED, "INC-9012", TENANT, "a5_executor", {
        "run_id": "interrupted-run", "step_number": 1, "status": "OUTCOME_UNKNOWN",
    })
    audit.record(AuditEventTypeEnum.STEP_STARTED, "INC-9012", TENANT, "a5_executor", {
        "run_id": "interrupted-run", "step_number": 1, "is_rollback": True,
        "tool": "winrm_jea", "operation": "start_service",
    })
    audit.record(AuditEventTypeEnum.STEP_FINISHED, "INC-9012", TENANT, "a5_executor", {
        "run_id": "interrupted-run", "step_number": 1, "is_rollback": True, "status": "SUCCEEDED",
    })
    audit.record(AuditEventTypeEnum.STEP_VERIFIED, "INC-9012", TENANT, "a6_verifier", {
        "step_number": 1, "is_rollback": True, "verification": {"status": "PASSED"},
    })
    registry, _ = build_mock_registry()
    runtime = EngineRuntime(db=db, audit_store=audit, registry=registry, issues=IssueBoard())
    report_outcomes = []
    build_report = runtime.report_generator.build

    def capture_report_outcome(*args, **kwargs):
        report_outcomes.append(args[0])
        return build_report(*args, **kwargs)

    monkeypatch.setattr(runtime.report_generator, "build", capture_report_outcome)
    configure_console_services(ConsoleServices(registry, audit, EvidenceStore(db), TelemetryCollector(), runtime.issues))
    configure_engine_runtime(runtime)

    try:
        response = TestClient(create_api_app()).get("/api/v1/reports/INC-9012", headers=_auth())
        assert response.status_code == 200
        report = response.json()
        assert report["final_status"] == FinalStatusEnum.NEEDS_HUMAN_INTERVENTION.value
        assert report["escalate"] is True
        assert report["audit_chain_valid"] is True
        assert report["reasons"]
        assert report_outcomes[-1].steps_succeeded == 0
        assert report_outcomes[-1].steps_verified == 0
    finally:
        configure_engine_runtime(None)
        configure_console_services(None)
        db.close()


def test_write_tokens_file_updates_target(tmp_path):
    from scripts.run_full_console import _write_tokens_file

    target = tmp_path / "tokens.txt"
    _write_tokens_file(str(target), {"op.1": "tok-abc", "sec.1": "tok-xyz"}, "http://127.0.0.1:8100")
    written = target.read_text(encoding="utf-8")
    assert "http://127.0.0.1:8100" in written
    assert "op.1:" in written and "tok-abc" in written
    assert "sec.1:" in written and "tok-xyz" in written
