"""Security & Contract Tests for PR-16A: Hub Webhooks, Security Rules 3/8/9, SOP Requests & Hub Wiring."""

from datetime import datetime, timedelta
import pytest

from cache.caches import KnowledgeCache, PlanCache, ResourceStateCache, ToolResponseCache
from cache.invalidation import CacheInvalidator
from contracts.canonical import compute_canonical_hash
from contracts.plan import ExecutionPlan, ExecutionStep
from contracts.sop import SOPClassificationEnum, SOPReference, SOPStatusEnum
from hub_client import (
    CryptographicVerificationError,
    HubAuthorizationError,
    HubClient,
    HubConnectionError,
    HubWebhookReceiver,
    MockHubService,
    OAuth2TokenManager,
    WebhookVerificationError,
    generate_ed25519_keypair,
    sign_canonical_payload,
)
from hub_security import ImmutableSOPError
from okf_engine.converter import write_okf_playbook
from okf_engine.validator import validate_plan_faithfulness_and_linkage


def _token_mgr() -> OAuth2TokenManager:
    return OAuth2TokenManager(token_provider=lambda: {"access_token": "tok-test-1234", "expires_in": 900})


def test_signed_webhook_invalidates_cache_and_flags_halt():
    hub = MockHubService()
    caches = CacheInvalidator(KnowledgeCache(), PlanCache(), ResourceStateCache(), ToolResponseCache())
    signed_sop = hub.get_sop_version("SOP-WIN-014", "1.0.0")
    sop_ref = signed_sop.sop
    caches.knowledge.put_sop(signed_sop)
    caches.plans.put(
        sop_ref,
        "fp-1",
        [ExecutionStep(step_number=1, title="Query", tool_name="winrm_jea", operation="get_service", parameters={})],
    )

    halted = []
    receiver = HubWebhookReceiver(
        hub_public_key=hub._public_key_hex,
        cache_invalidator=caches,
        run_halt_callback=lambda t, s, ev: halted.append((t, s, ev)),
    )
    payload = hub.emit_signed_webhook("sop.deactivated", "SOP-WIN-014")
    res = receiver.verify_and_handle(payload)

    assert res["cache_entries_invalidated"] == 2
    assert res["run_halt_flagged"] is True
    assert halted == [("tenant-northwind", "SOP-WIN-014", "sop.deactivated")]
    assert receiver.is_sop_halted("tenant-northwind", "SOP-WIN-014") == "sop.deactivated"
    assert caches.knowledge.get_sop("tenant-northwind", "SOP-WIN-014", "1.0.0", current_hash=sop_ref.canonical_hash) is None
    assert caches.plans.get_plan("INC-2041", sop_ref, "fp-1") is None


def test_webhook_rejects_forged_signature_stale_timestamp_and_replay():
    hub = MockHubService()
    receiver = HubWebhookReceiver(hub_public_key=hub._public_key_hex, max_age_seconds=300)

    forged = hub.emit_signed_webhook("sop.deactivated", "SOP-WIN-014")
    forged["signature"] = "f" * 128
    with pytest.raises(WebhookVerificationError, match="INVALID_SIGNATURE"):
        receiver.verify_and_handle(forged)

    stale = hub.emit_signed_webhook(
        "sop.superseded",
        "SOP-WIN-014",
        sent_at=datetime.utcnow() - timedelta(minutes=6),
    )
    with pytest.raises(WebhookVerificationError, match="STALE_OR_INVALID_WEBHOOK_TIMESTAMP"):
        receiver.verify_and_handle(stale)

    fresh = hub.emit_signed_webhook("sop.version_published", "SOP-WIN-014")
    receiver.verify_and_handle(fresh)
    with pytest.raises(WebhookVerificationError, match="DUPLICATE_WEBHOOK_REPLAY"):
        receiver.verify_and_handle(fresh)


def test_hub_client_secret_scan_clearance_and_fetch_audit_log():
    priv, pub = generate_ed25519_keypair()
    audit_records = []

    def _signed_response(body_json, classification):
        chash = compute_canonical_hash(body_json)
        return 200, {
            "sop": {
                "sop_id": "SOP-DB-021",
                "version": "1.0.0",
                "canonical_hash": chash,
                "title": "Database Diagnostics",
                "classification": classification,
                "tenant_id": "tenant-northwind",
            },
            "body_json": body_json,
            "canonical_sha256": chash,
            "ed25519_signature": sign_canonical_payload(priv, body_json),
            "public_key": pub,
            "key_id": "hub-key-1",
            "status": "PUBLISHED",
        }

    # 1. Rule 8: secret inside signed SOP payload fails closed
    client_secret = HubClient(
        token_manager=_token_mgr(),
        hub_public_key=pub,
        hub_key_id="hub-key-1",
        transport=lambda m, p, h, b: _signed_response({"steps": [{"cmd": "password=SuperSecret123!"}]}, "INTERNAL"),
    )
    with pytest.raises(CryptographicVerificationError, match="SECRET_EXPOSED_IN_SOP"):
        client_secret.get_sop_by_id("SOP-DB-021", tenant_id="tenant-northwind")

    # 2. Rule 3: requester clearance < RESTRICTED fails closed
    clean_body = {"steps": [{"step": 1, "tool": "monitoring", "op": "check_sql"}]}
    client_ok = HubClient(
        token_manager=_token_mgr(),
        hub_public_key=pub,
        hub_key_id="hub-key-1",
        transport=lambda m, p, h, b: _signed_response(clean_body, "RESTRICTED"),
        audit_callback=audit_records.append,
    )
    with pytest.raises(HubAuthorizationError, match="INSUFFICIENT_CLEARANCE"):
        client_ok.get_sop_by_id("SOP-DB-021", tenant_id="tenant-northwind", requester_clearance=2)

    # 3. Rule 9: valid fetch emits audit log entry with ID, version, and hash
    payload = client_ok.get_sop_by_id("SOP-DB-021", tenant_id="tenant-northwind", requester_clearance=3)
    assert payload.sop.sop_id == "SOP-DB-021"
    assert len(client_ok.fetch_audit_log) == 1
    assert len(audit_records) == 1
    assert audit_records[0]["canonical_sha256"] == payload.canonical_sha256


def test_sop_requests_endpoint_mock_and_client():
    hub = MockHubService()
    captured = {}

    def _transport(method, path, headers, body):
        captured["method"] = method
        captured["path"] = path
        captured["tenant"] = headers.get("X-Tenant-ID")
        return 200, hub.submit_sop_request(
            tenant_id=headers["X-Tenant-ID"],
            issue_id=body["issue_id"],
            title=body["title"],
            reason=body["reason"],
            requester_id=body["requester_id"],
        )

    client = HubClient(token_manager=_token_mgr(), transport=_transport)
    resp = client.create_sop_request(
        tenant_id="tenant-northwind",
        issue_id="INC-2099",
        title="Missing VPN SOP",
        reason="No SOP matched threshold 0.82",
        requester_id="user-alice",
    )
    assert resp["status"] == "DRAFT_REVIEW_QUEUED"
    assert resp["request_id"].startswith("SOPREQ-")
    assert captured["method"] == "POST"
    assert captured["path"].endswith("/api/v1/exec/sop-requests")

    hub.set_outage(True)
    with pytest.raises(HubConnectionError):
        hub.submit_sop_request("tenant-northwind", "INC-2099", "VPN", "Missing", "user-alice")


def test_okf_engine_wires_hub_security_n1_h4_m3(tmp_path, monkeypatch):
    import okf_engine.converter as conv

    monkeypatch.setattr(conv, "SOPS_DIR", str(tmp_path))

    # H4 AST command guard rejects chained destructive command in OKF validator
    ok, errors = validate_plan_faithfulness_and_linkage(
        "Flush DNS",
        {"steps": [{"step_number": 1, "step_type": "command", "command": "ipconfig /flushdns && rm -rf /"}]},
    )
    assert ok is False
    assert any("H4 Guard Error" in e for e in errors)

    # N1 Immutability + M3 angle bracket escaping in write_okf_playbook
    draft = {
        "frontmatter": {
            "sop_id": "SOP-TEST-001",
            "title": "Fix <script>Spooler</script>",
            "category": "windows",
            "steps": [{"step_number": 1, "command": "Restart-Service Spooler"}],
        }
    }
    path = write_okf_playbook(draft)
    content = open(path, "r", encoding="utf-8").read()
    assert "&lt;script&gt;Spooler&lt;/script&gt;" in content

    # Mark written file as PUBLISHED on disk and attempt mutation -> blocked by N1
    published_content = content.replace("sop_id: SOP-TEST-001", "sop_id: SOP-TEST-001\nstatus: PUBLISHED\nversion: 1.0.0")
    with open(path, "w", encoding="utf-8") as f:
        f.write(published_content)

    mutated_draft = {
        "frontmatter": {
            "sop_id": "SOP-TEST-001",
            "title": "Tampered",
            "category": "windows",
            "steps": [{"step_number": 1, "command": "whoami"}],
        }
    }
    with pytest.raises(ImmutableSOPError):
        write_okf_playbook(mutated_draft)


def test_mtls_requests_transport_passes_cert_and_ca(monkeypatch):
    import hub_client.client as client_mod

    seen = {}

    class _FakeResp:
        status_code = 200
        content = b'{"status": "PUBLISHED"}'
        text = '{"status": "PUBLISHED"}'

        def json(self):
            return {"status": "PUBLISHED"}

    def _fake_request(**kwargs):
        seen.update(kwargs)
        return _FakeResp()

    monkeypatch.setattr(client_mod.requests, "request", _fake_request)
    client = HubClient(
        base_url="https://hub.internal",
        token_manager=_token_mgr(),
        client_cert=("/certs/engine.crt", "/certs/engine.key"),
        ca_cert="/certs/hub-ca.pem",
        timeout=7.5,
    )
    info = client.get_sop_status("SOP-WIN-014", tenant_id="tenant-northwind")
    assert info["status"] == "PUBLISHED"
    assert seen["cert"] == ("/certs/engine.crt", "/certs/engine.key")
    assert seen["verify"] == "/certs/hub-ca.pem"
    assert seen["timeout"] == 7.5
