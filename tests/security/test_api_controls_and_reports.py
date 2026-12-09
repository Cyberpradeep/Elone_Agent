"""Security and integration tests for PR-18 API controls, reports, autonomy, webhooks, and legacy lockdown."""

from datetime import datetime, timezone
import pytest
from fastapi.testclient import TestClient

from api import (
    GLOBAL_APPROVAL_MANAGER,
    GLOBAL_PLAN_REGISTRY,
    clear_pending_promotions,
    configure_engine_runtime,
    configure_webhook_receiver,
    create_api_app,
)
from api.auth import AuthenticatedUser, create_access_token
from api.routes_webhooks import router as _wr  # ensure module loads cleanly
from autonomy.modes import ModeRouter
from autonomy.scorecard import AutonomyScorecard
from contracts.policy import EnvironmentEnum
from hub_client.crypto import generate_ed25519_keypair, sign_canonical_payload
from hub_client.webhooks import HubWebhookReceiver
from orchestrator.kill_switch import KillSwitch
from orchestrator.lifecycle import PauseController
from orchestrator.runtime import EngineRuntime

TENANT = "tenant-northwind"


def _auth(user_id: str, roles: list[str], *, clearance: int = 3, tenant: str = TENANT) -> dict[str, str]:
    tok = create_access_token(AuthenticatedUser(user_id=user_id, tenant_id=tenant, roles=roles, clearance=clearance))
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture
def api_env():
    GLOBAL_PLAN_REGISTRY.clear()
    with GLOBAL_APPROVAL_MANAGER._lock:
        GLOBAL_APPROVAL_MANAGER._requests.clear()
        GLOBAL_APPROVAL_MANAGER._records.clear()
    clear_pending_promotions()

    scorecard = AutonomyScorecard(qualification_threshold=2)
    rt = EngineRuntime(
        approval_manager=GLOBAL_APPROVAL_MANAGER,
        scorecard=scorecard,
        mode_router=ModeRouter(scorecard, strict_enforcement=True, require_promotion=True),
        kill_switch=KillSwitch(),
        pause_controller=PauseController(),
    )
    configure_engine_runtime(rt)

    priv, pub = generate_ed25519_keypair()
    halted: list[tuple[str, str, str]] = []
    receiver = HubWebhookReceiver(
        hub_public_key=pub,
        run_halt_callback=lambda t, s, ev: halted.append((t, s, ev)),
    )
    configure_webhook_receiver(receiver)

    yield TestClient(create_api_app()), rt, priv, halted

    configure_engine_runtime(None)
    configure_webhook_receiver(None)
    clear_pending_promotions()
    GLOBAL_PLAN_REGISTRY.clear()


def test_every_new_route_requires_auth_and_enforces_clearance(api_env):
    client, *_ = api_env
    protected = [
        ("post", "/api/v1/runs/INC-2041/start", {"raw_text": "Spooler down on PRN-SRV-01"}),
        ("post", "/api/v1/runs/INC-2041/mode", {"mode": "SHADOW"}),
        ("post", "/api/v1/runs/INC-2041/pause", None),
        ("post", "/api/v1/runs/INC-2041/resume", None),
        ("post", "/api/v1/runs/INC-2041/cancel", None),
        ("post", "/api/v1/runs/INC-2041/request-human", None),
        ("post", "/api/v1/runs/INC-2041/reset", None),
        ("get", "/api/v1/kill-switch/status", None),
        ("post", "/api/v1/kill-switch/engage", {}),
        ("post", "/api/v1/kill-switch/disengage", {}),
        ("get", "/api/v1/autonomy/scorecards", None),
        ("post", "/api/v1/autonomy/SOP-WIN-014/TEST/promote", None),
        ("get", "/api/v1/reports/INC-2041", None),
    ]
    for method, url, body in protected:
        resp = getattr(client, method)(url, json=body) if body is not None else getattr(client, method)(url)
        assert resp.status_code == 401, f"{method} {url} should reject unauthenticated access"

    # EC-16: Viewer / low-clearance cannot start execution runs or touch kill switch
    r_viewer = client.post(
        "/api/v1/runs/INC-2041/start",
        json={"raw_text": "Spooler down on PRN-SRV-01"},
        headers=_auth("viewer.1", ["viewer"], clearance=1),
    )
    assert r_viewer.status_code == 403

    r_op_kill = client.post(
        "/api/v1/kill-switch/engage",
        json={},
        headers=_auth("op.1", ["operator"], clearance=2),
    )
    assert r_op_kill.status_code == 403


def test_start_approve_resume_report_and_tenant_isolation(api_env):
    client, *_ = api_env
    op1 = _auth("op.1", ["operator"], clearance=3)
    op2 = _auth("op.2", ["operator"], clearance=3)
    other = _auth("other.1", ["operator"], clearance=3, tenant="tenant-other")

    started = client.post(
        "/api/v1/runs/INC-2041/start",
        json={"raw_text": "Print spooler service stuck on PRN-SRV-01", "requested_mode": "SUPERVISED"},
        headers=op1,
    )
    assert started.status_code == 200
    payload = started.json()
    assert payload["workflow_state"] == "AWAITING_APPROVAL"
    plan_hash = payload["plan_hash"]

    # Cross-tenant cannot read report, pause, or resume
    assert client.get("/api/v1/reports/INC-2041", headers=other).status_code == 403
    assert client.post("/api/v1/runs/INC-2041/pause", headers=other).status_code == 403

    # Cannot resume before approval
    assert client.post("/api/v1/runs/INC-2041/resume", headers=op2).status_code == 409

    # Approve by different operator, then resume execution
    app_resp = client.post(
        "/api/v1/plans/INC-2041/approve",
        json={"plan_hash": plan_hash},
        headers=op2,
    )
    assert app_resp.status_code == 200 and app_resp.json()["is_authorized"] is True

    resumed = client.post("/api/v1/runs/INC-2041/resume", headers=op2)
    assert resumed.status_code == 200
    assert resumed.json()["workflow_state"] == "COMPLETED"

    report = client.get("/api/v1/reports/INC-2041", headers=op1)
    assert report.status_code == 200
    rep_json = report.json()
    assert rep_json["final_status"] == "SUCCESS"
    assert rep_json["audit_chain_valid"] is True
    assert rep_json["evidence_complete"] is True


def test_background_resume_returns_immediately_and_completes(api_env):
    import time

    client, rt, _, _ = api_env
    op1 = _auth("op.1", ["operator"], clearance=3)
    op2 = _auth("op.2", ["operator"], clearance=3)
    client.post(
        "/api/v1/runs/INC-2090/start",
        json={"raw_text": "Print spooler service stuck on PRN-SRV-01"},
        headers=op1,
    )
    plan_hash = client.get("/api/v1/plans/INC-2090", headers=op1).json()["plan_hash"]
    client.post("/api/v1/plans/INC-2090/approve", json={"plan_hash": plan_hash}, headers=op2)

    bg = client.post("/api/v1/runs/INC-2090/resume?background=true", headers=op2)
    assert bg.status_code == 200
    assert bg.json()["workflow_state"] == "EXECUTING"

    deadline = time.time() + 5.0
    while time.time() < deadline:
        rep = client.get("/api/v1/reports/INC-2090", headers=op1)
        if rep.status_code == 200 and rep.json().get("final_status") == "SUCCESS":
            break
        time.sleep(0.05)
    assert client.get("/api/v1/reports/INC-2090", headers=op1).json()["final_status"] == "SUCCESS"


def test_mode_switch_kill_switch_and_controls(api_env):
    client, rt, _, _ = api_env
    op = _auth("op.1", ["operator"], clearance=3)
    lead = _auth("lead.1", ["lead_operator"], clearance=4)

    # Start INC-2051
    assert client.post(
        "/api/v1/runs/INC-2051/start",
        json={"raw_text": "Print spooler stuck on PRN-SRV-01"},
        headers=op,
    ).status_code == 200

    # Pre-execution snapshot report & missing issue 404
    assert client.get("/api/v1/reports/INC-9999", headers=op).status_code == 404
    snap = client.get("/api/v1/reports/INC-2051", headers=op)
    assert snap.status_code == 200
    assert snap.json()["final_status"] == "BLOCKED"

    # Strict ModeRouter blocks unqualified POLICY_BASED promotion switch
    assert client.post(
        "/api/v1/runs/INC-2051/mode",
        json={"mode": "POLICY_BASED"},
        headers=op,
    ).status_code == 403

    assert client.post("/api/v1/runs/INC-2051/pause", headers=op).json()["state"] == "PAUSED"
    assert client.post("/api/v1/runs/INC-2051/request-human", headers=op).json()["state"] == "NEEDS_HUMAN"
    assert client.post("/api/v1/runs/INC-2051/reset", headers=op).json()["state"] == "RESET"

    # Global kill switch halts next run immediately
    assert client.get("/api/v1/kill-switch/status", headers=op).json()["engaged"] is False
    assert client.post("/api/v1/kill-switch/engage", json={"reason": "Drill"}, headers=lead).json()["engaged"] is True
    assert client.get("/api/v1/kill-switch/status", headers=op).json()["engaged"] is True
    killed = client.post(
        "/api/v1/runs/INC-2052/start",
        json={"raw_text": "Print spooler stuck on PRN-SRV-01"},
        headers=op,
    )
    assert killed.json()["workflow_state"] == "STOPPED_KILL_SWITCH"
    assert client.post("/api/v1/kill-switch/disengage", json={}, headers=lead).json()["engaged"] is False
    assert client.get("/api/v1/kill-switch/status", headers=op).json()["engaged"] is False


def test_autonomy_scorecard_and_dual_l4_promotion(api_env):
    client, rt, _, _ = api_env
    rt.scorecard.record_run("SOP-WIN-014", True, environment=EnvironmentEnum.TEST)
    rt.scorecard.record_run("SOP-WIN-014", True, environment=EnvironmentEnum.TEST)

    op = _auth("op.1", ["operator"], clearance=3)
    lead = _auth("lead.1", ["lead_operator"], clearance=4)
    sec = _auth("sec.1", ["security_reviewer"], clearance=4)

    cards = client.get("/api/v1/autonomy/scorecards", headers=op)
    assert cards.status_code == 200 and len(cards.json()["scorecards"]) == 1

    assert client.post("/api/v1/autonomy/SOP-WIN-014/TEST/promote", headers=op).status_code == 403
    first = client.post("/api/v1/autonomy/SOP-WIN-014/TEST/promote", headers=lead)
    assert first.status_code == 200 and first.json()["status"] == "PENDING_SECOND_APPROVER"
    assert client.post("/api/v1/autonomy/SOP-WIN-014/TEST/promote", headers=lead).status_code == 403

    second = client.post("/api/v1/autonomy/SOP-WIN-014/TEST/promote", headers=sec)
    assert second.status_code == 200
    assert second.json()["status"] == "PROMOTED"
    assert second.json()["scorecard"]["active_mode"] == "POLICY_BASED"


def test_hub_webhook_verification_and_legacy_server_lockdown(api_env):
    client, _, priv, halted = api_env

    # Invalid webhook signature -> 401
    bad_payload = {
        "event_id": "EVT-1001", "event_type": "sop.deactivated", "tenant_id": TENANT,
        "sop_id": "SOP-WIN-014", "sent_at": datetime.now(timezone.utc).isoformat(), "signature": "0" * 128,
    }
    assert client.post("/api/v1/webhooks/hub", json=bad_payload).status_code == 401

    unsigned = {
        "event_id": "EVT-1002", "event_type": "sop.deactivated", "tenant_id": TENANT,
        "sop_id": "SOP-WIN-014", "sop_version": None, "sent_at": datetime.now(timezone.utc).isoformat(),
    }
    unsigned["signature"] = sign_canonical_payload(priv, unsigned)
    ok = client.post("/api/v1/webhooks/hub", json=unsigned)
    assert ok.status_code == 200
    assert halted == [(TENANT, "SOP-WIN-014", "sop.deactivated")]

    # Legacy prototype server.py mutating/ingestion routes fail closed with 410 Gone
    import server as legacy_server

    legacy_client = TestClient(legacy_server.app)
    assert legacy_client.post("/api/tickets", json={"ticket_raw": "test"}).status_code == 410
    assert legacy_client.post("/api/tickets/t1/approve", json={}).status_code == 410
    assert legacy_client.post("/api/tickets/t1/reject", json={"reason": "x"}).status_code == 410
    assert legacy_client.post("/api/ingestion/jobs/j1/confirm", json={
        "provider": "windows", "category": "ops", "sop_title": "x", "sop_description": "x",
        "required_entities": [], "trigger_words": [], "steps": [],
    }).status_code == 410


def test_reset_invalidates_prior_approval_and_allows_reapproval(api_env):
    """Resetting an issue must invalidate old plan_hash approvals so Run #2 starts PENDING cleanly."""
    client, rt, _, _ = api_env
    op1 = _auth("op.1", ["operator"], clearance=3)
    op2 = _auth("op.2", ["operator"], clearance=3)

    s1 = client.post("/api/v1/runs/INC-2042/start", json={"raw_text": "DNS resolution failing on WKS-0142", "requested_mode": "SUPERVISED"}, headers=op1)
    assert s1.status_code == 200
    plan_hash = s1.json()["plan_hash"]
    assert client.post("/api/v1/plans/INC-2042/approve", json={"plan_hash": plan_hash}, headers=op2).status_code == 200
    assert client.post("/api/v1/runs/INC-2042/resume", headers=op2).json()["workflow_state"] == "COMPLETED"

    # Reset and run again (produces same plan_hash)
    assert client.post("/api/v1/runs/INC-2042/reset", headers=op1).status_code == 200
    s2 = client.post("/api/v1/runs/INC-2042/start", json={"raw_text": "DNS resolution failing on WKS-0142", "requested_mode": "SUPERVISED"}, headers=op1)
    assert s2.status_code == 200 and s2.json()["workflow_state"] == "AWAITING_APPROVAL"

    gate2 = client.get("/api/v1/plans/INC-2042/approvals", headers=op2)
    assert gate2.status_code == 200
    body2 = gate2.json()
    assert body2["is_authorized"] is False
    assert body2["record"]["status"] == "PENDING"
    assert body2["record"]["approver_ids"] == []

    assert client.post("/api/v1/plans/INC-2042/approve", json={"plan_hash": plan_hash}, headers=op2).status_code == 200
    assert client.post("/api/v1/runs/INC-2042/resume", headers=op2).json()["workflow_state"] == "COMPLETED"


def test_two_issues_with_identical_plan_hash_have_isolated_approvals(api_env):
    """Submitting a second ticket with the exact same SOP & host must not inherit Run #1's approval."""
    client, _, _, _ = api_env
    op1 = _auth("op.1", ["operator"], clearance=3)
    op2 = _auth("op.2", ["operator"], clearance=3)

    s1 = client.post("/api/v1/runs/INC-2042/start", json={"raw_text": "DNS resolution failing on WKS-0142", "requested_mode": "SUPERVISED"}, headers=op1)
    plan_hash = s1.json()["plan_hash"]
    assert client.post("/api/v1/plans/INC-2042/approve", json={"plan_hash": plan_hash}, headers=op2).status_code == 200
    assert client.post("/api/v1/runs/INC-2042/resume", headers=op2).json()["workflow_state"] == "COMPLETED"

    s2 = client.post("/api/v1/runs/INC-2060/start", json={"raw_text": "DNS resolution failing on WKS-0142", "requested_mode": "SUPERVISED"}, headers=op1)
    assert s2.status_code == 200 and s2.json()["plan_hash"] == plan_hash
    gate2 = client.get("/api/v1/plans/INC-2060/approvals", headers=op2).json()
    assert gate2["is_authorized"] is False
    assert gate2["record"]["status"] == "PENDING"
    assert gate2["record"]["approver_ids"] == []
