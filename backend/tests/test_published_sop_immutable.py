"""
N1: Published SOPs are read-only.

PUT  /api/governance/sops/{sop_id}/canonical and
POST /api/governance/sops/{sop_id}/sync-playbook must never write to a published SOP.
They answer 409 "published_immutable" (after the auth, tenant and clearance checks) and
leave the canonical JSON and the playbook .md byte-for-byte unchanged. Changes go through
re-ingestion, which creates a new draft that needs security review again.

Runs in a subprocess so the server binds to an isolated temporary knowledge base.
"""

import os
import sys
import tempfile
import unittest
import subprocess

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


_SUBPROCESS_DRIVER = r'''
import os
import sys
import json
from unittest.mock import patch
from starlette.testclient import TestClient

sys.path.insert(0, os.environ["ELONE_BACKEND_DIR"])

import server
import api.context as ctx
import api.routes_ingestion as routes_ingestion
from auth.models import AuthPrincipal
from auth.tokens import create_access_token
from auth.config import get_auth_audit_log_path

client = TestClient(server.app)


def _hdr(sub, identity, roles, tenant="tn_northwind", clearance="L1"):
    p = AuthPrincipal(
        sub=sub, identity=identity, display_name=identity, roles=roles,
        tenant_id=tenant, clearance=clearance, actor_type="human",
    )
    tok, _, _ = create_access_token(p, ttl_seconds=600)
    return {"Authorization": f"Bearer {tok}"}


HDR_ALICE = _hdr("usr_n1_alice", "alice@northwind.example", ["process_owner"])
HDR_BOB = _hdr("usr_n1_bob", "bob@northwind.example", ["process_owner"])
HDR_SEC = _hdr("usr_n1_sec", "sec@northwind.example", ["security_reviewer"], clearance="L2")
HDR_ADMIN = _hdr("usr_n1_adm", "admin@northwind.example", ["admin"], clearance="L3")
HDR_CAROL_OTHER_TENANT = _hdr("usr_n1_carol", "carol@globex.example", ["process_owner"], tenant="tn_globex", clearance="L3")
HDR_ADMIN_OTHER_TENANT = _hdr("usr_n1_adm_b", "admin@globex.example", ["admin"], tenant="tn_globex", clearance="L3")


def write_upload(name, text):
    p = os.path.join(ctx.tenant_uploads_dir("tn_northwind"), name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)


SOP_TEXTS = {
    "dns_flush.txt": "Purpose: Flush the DNS cache\n1. Run ipconfig /flushdns in a terminal\n2. Check the date with Get-Date\n",
    "proxy_reset.txt": "Purpose: Reset the WinHTTP proxy\n1. Reset the proxy with netsh winhttp reset proxy\n",
}
STEPS = {
    "dns_flush.txt": [
        ("Flush the DNS cache", "ipconfig /flushdns", "Run ipconfig /flushdns in a terminal"),
        ("Check the date", "Get-Date", "Check the date with Get-Date"),
    ],
    "proxy_reset.txt": [
        ("Reset the WinHTTP proxy", "netsh winhttp reset proxy", "Reset the proxy with netsh winhttp reset proxy"),
    ],
}


def fake_plan(filepath, override_sop_id=None, feedback_override=None, pre_extracted_text=None, *args, **kwargs):
    base = os.path.basename(filepath)
    sid = override_sop_id or "SOP-FAKE"
    return {
        "sop_id": sid,
        "is_executable": True,
        "confidence_score": 0.96,
        "confidence_level": "High",
        "raw_text": pre_extracted_text or SOP_TEXTS[base],
        "vlm_reports": [],
        "frontmatter": {
            "sop_id": sid,
            "title": f"N1 test SOP {base}",
            "category": "network",
            "platform": "system",
            "description": "Published SOP immutability test.",
            "is_executable": True,
            "steps": [
                {"step_number": i, "step_type": "command", "sop_step_description": d, "command": c, "source_quote": q}
                for i, (d, c, q) in enumerate(STEPS[base], start=1)
            ],
        },
    }


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def audit_events():
    path = get_auth_audit_log_path()
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


for name, text in SOP_TEXTS.items():
    write_upload(name, text)

with patch.object(routes_ingestion.jit_converter, "plan_okf_from_raw", side_effect=fake_plan):
    # --- Setup: ingest -> security review approve -> process owner publish ---
    ing = client.post("/api/uploads/ingest", headers=HDR_ALICE, json={"filename": "dns_flush.txt", "sop_id": "SOP-N1-PUB"})
    assert ing.status_code == 200, ing.text
    sop_id = ing.json()["sop_id"]
    app = client.post(
        f"/api/governance/review-tasks/{ing.json()['task_id']}/decision",
        headers=HDR_SEC,
        json={"decision": "approve", "confirmed_classification": True},
    )
    assert app.status_code == 200, app.text
    pub = client.post(f"/api/governance/sops/{sop_id}/publish", headers=HDR_ALICE, json={})
    assert pub.status_code == 200, pub.text
    md_path = pub.json()["playbook_path"]
    canon_path = os.path.join(os.path.dirname(md_path), f"{sop_id}.canonical.json")
    assert os.path.isfile(md_path) and os.path.isfile(canon_path)
    canon_before = read_bytes(canon_path)
    md_before = read_bytes(md_path)

    published = client.get(f"/api/governance/sops/{sop_id}/canonical", headers=HDR_ALICE)
    assert published.status_code == 200, published.text
    tampered = published.json()
    assert tampered["lifecycle"]["state"] == "published"
    tampered["title"] = "TAMPERED TITLE"
    tampered["steps"][0]["action"] = "Remove-Item -Recurse C:\\ (tampered)"

    # --- a) PUT canonical on a published SOP -> 409, canonical file unchanged ---
    for who in (HDR_ALICE, HDR_ADMIN):
        r = client.put(f"/api/governance/sops/{sop_id}/canonical", headers=who, json=tampered)
        assert r.status_code == 409, r.text
        assert r.json() == {
            "error": ("Published SOPs are read-only. To change it, an admin deletes the published playbook, "
                      "then re-ingest the SOP for review."),
            "error_code": "published_immutable",
        }, r.json()
    assert read_bytes(canon_path) == canon_before, "published canonical JSON was modified"
    assert read_bytes(md_path) == md_before, "published playbook was modified by canonical PUT"

    # --- b) POST sync-playbook on a published SOP -> 409, playbook unchanged ---
    for who in (HDR_ADMIN, HDR_ALICE):
        for payload in ({"canonical_sop": tampered}, tampered, {}):
            r = client.post(f"/api/governance/sops/{sop_id}/sync-playbook", headers=who, json=payload)
            assert r.status_code == 409 and r.json()["error_code"] == "published_immutable", r.text
    assert read_bytes(md_path) == md_before, "published playbook was modified by sync-playbook"
    assert read_bytes(canon_path) == canon_before, "published canonical JSON was modified by sync-playbook"

    # Refused attempts are written to the auth audit log
    events = audit_events()
    refused_put = [e for e in events if e["event"] == "published_canonical_update_refused"]
    refused_sync = [e for e in events if e["event"] == "published_playbook_sync_refused"]
    assert len(refused_put) == 2 and len(refused_sync) == 6, (len(refused_put), len(refused_sync))
    assert all(e["status"] == "rejected" and f"sop_id={sop_id}" in (e["detail"] or "") for e in refused_put + refused_sync)
    assert {e["identity"] for e in refused_put} == {"alice@northwind.example", "admin@northwind.example"}

    # --- c) other tenant gets 403/404 (never 409), so the route does not reveal the SOP exists ---
    for who in (HDR_CAROL_OTHER_TENANT, HDR_ADMIN_OTHER_TENANT):
        r_put = client.put(f"/api/governance/sops/{sop_id}/canonical", headers=who, json=tampered)
        r_sync = client.post(f"/api/governance/sops/{sop_id}/sync-playbook", headers=who, json={"canonical_sop": tampered})
        for r in (r_put, r_sync):
            assert r.status_code in (403, 404), r.text
            assert "published_immutable" not in r.text, r.text
    # Unknown SOP id still answers 409 not_published (unchanged behaviour)
    r_unknown = client.put("/api/governance/sops/SOP-N1-NOPE/canonical", headers=HDR_ALICE, json={})
    assert r_unknown.status_code == 409 and r_unknown.json()["error_code"] == "not_published", r_unknown.text

    # --- d) security_reviewer still gets 403 ---
    assert client.put(f"/api/governance/sops/{sop_id}/canonical", headers=HDR_SEC, json=tampered).status_code == 403
    assert client.post(f"/api/governance/sops/{sop_id}/sync-playbook", headers=HDR_SEC, json={"canonical_sop": tampered}).status_code == 403
    assert read_bytes(canon_path) == canon_before and read_bytes(md_path) == md_before

    # Published SOP stays readable (GET is unchanged)
    assert client.get(f"/api/governance/sops/{sop_id}/canonical", headers=HDR_ALICE).json()["title"] != "TAMPERED TITLE"

    # --- e) draft canonical edit (PUT /api/governance/drafts/{id}/canonical) still works ---
    ing_d = client.post("/api/uploads/ingest", headers=HDR_ALICE, json={"filename": "proxy_reset.txt", "sop_id": "SOP-N1-DRAFT"})
    assert ing_d.status_code == 200, ing_d.text
    draft_id = ing_d.json()["sop_id"]
    # Draft routes on the published-SOP endpoints still answer not_published
    r_np = client.put(f"/api/governance/sops/{draft_id}/canonical", headers=HDR_ALICE, json={})
    assert r_np.status_code == 409 and r_np.json()["error_code"] == "not_published", r_np.text

    with open(os.path.join(ctx.DRAFTS_DIR, f"{draft_id}.draft.json"), "r", encoding="utf-8") as f:
        draft_canon = json.load(f)["canonical_draft"]
    draft_canon["steps"][0]["action"] = "Reset the WinHTTP proxy (edited by bob)"
    r_ed = client.put(f"/api/governance/drafts/{draft_id}/canonical", headers=HDR_BOB, json={"canonical": draft_canon})
    assert r_ed.status_code == 200, r_ed.text
    assert r_ed.json()["status"] == "saved" and r_ed.json()["last_editor"] == "bob@northwind.example", r_ed.json()
    with open(os.path.join(ctx.DRAFTS_DIR, f"{draft_id}.draft.json"), "r", encoding="utf-8") as f:
        saved = json.load(f)["canonical_draft"]
    assert saved["steps"][0]["action"] == "Reset the WinHTTP proxy (edited by bob)", saved["steps"][0]

    # --- f) re-ingestion creates a new draft that needs review ---
    # While the playbook is live, ingesting the same SOP is refused (unchanged behaviour): delete first.
    r_live = client.post("/api/uploads/ingest", headers=HDR_ALICE, json={"filename": "dns_flush.txt", "sop_id": sop_id, "reingest": True})
    assert r_live.status_code == 409 and r_live.json()["status"] == "duplicate", r_live.text
    del_res = client.request("DELETE", f"/api/sops/{sop_id}", headers=HDR_ADMIN, json={"reason": "Replace via re-ingest"})
    assert del_res.status_code == 200, del_res.text

    r_re = client.post("/api/uploads/ingest", headers=HDR_ALICE, json={"filename": "dns_flush.txt", "sop_id": sop_id, "reingest": True})
    assert r_re.status_code == 200, r_re.text
    d_re = r_re.json()
    assert d_re["status"] == "awaiting_review" and d_re["sop_id"] == sop_id, d_re
    assert d_re["task_id"], d_re
    assert os.path.isfile(os.path.join(ctx.DRAFTS_DIR, f"{sop_id}.draft.json"))
    # Nothing is published until a security reviewer approves again
    assert not os.path.exists(canon_path) and not os.path.exists(md_path)
    job_re = client.get(f"/api/governance/jobs/{d_re['job_id']}", headers=HDR_ALICE)
    assert job_re.status_code == 200 and job_re.json()["current_state"] == "awaiting_review", job_re.text
    tasks = {t["task_id"]: t for t in client.get("/api/governance/review-tasks", headers=HDR_SEC).json()["tasks"]}
    assert tasks[d_re["task_id"]]["status"] == "pending", tasks.get(d_re["task_id"])
    assert client.post(f"/api/governance/sops/{sop_id}/publish", headers=HDR_ALICE, json={}).status_code != 200

print("ALL_PUBLISHED_SOP_IMMUTABLE_ASSERTIONS_PASSED")
'''


class TestPublishedSopImmutable(unittest.TestCase):
    def test_published_sop_cannot_be_overwritten_and_changes_go_through_review(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            driver_path = os.path.join(tmpdir, "run_n1_driver.py")
            with open(driver_path, "w", encoding="utf-8") as f:
                f.write(_SUBPROCESS_DRIVER)

            env = dict(os.environ)
            env["ELONE_KB_DIR"] = tmpdir
            env["ELONE_BACKEND_DIR"] = BACKEND_DIR
            env["ELONE_ALLOW_INSECURE_DEV_KEY"] = "1"
            env.pop("ELONE_AUTH_AUDIT_LOG_PATH", None)

            proc = subprocess.run(
                [sys.executable, driver_path],
                capture_output=True,
                text=True,
                env=env,
                timeout=120,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"N1 published-immutable driver failed (exit {proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            self.assertIn("ALL_PUBLISHED_SOP_IMMUTABLE_ASSERTIONS_PASSED", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
