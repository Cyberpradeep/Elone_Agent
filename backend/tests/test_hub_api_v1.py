"""
Hub API v1 for the Execution Engine: read-only, Ed25519-signed published SOPs.

Runs a subprocess-isolated driver against a temporary knowledge base with a freshly generated
test keypair. Signatures are verified here independently with the `cryptography` library using
the engine's canonical JSON rule, not with the Hub's own helper.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
FIXTURE_PATH = os.path.join(os.path.dirname(__file__), "fixtures", "hub_api_v1_examples.json")


_SUBPROCESS_DRIVER = r'''
import os
import re
import sys
import json
import glob
import hashlib
import logging
import datetime
from unittest.mock import patch
from starlette.testclient import TestClient
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

sys.path.insert(0, os.environ["ELONE_BACKEND_DIR"])

import server
import api.context as ctx
import api.routes_ingestion as routes_ingestion
from auth.models import AuthPrincipal
from auth.tokens import create_access_token
from auth.config import get_auth_audit_log_path

client = TestClient(server.app)
TEST_PUBLIC_KEY_HEX = os.environ["TEST_PUBLIC_KEY_HEX"]
KEY_ENV = {k: os.environ[k] for k in ("ELONE_HUB_ED25519_PRIVATE_KEY", "ELONE_HUB_ED25519_KEY_ID")}

REF_KEYS = {"sop_id", "version", "canonical_hash", "title", "classification", "tenant_id",
            "description", "trigger_words", "required_entities", "category", "source_format"}
GET_KEYS = {"sop", "body_json", "canonical_sha256", "ed25519_signature", "key_id", "status", "signed_at"}
SOP_ID_RE = re.compile(r"^SOP-[A-Z0-9][A-Za-z0-9_-]{2,47}$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
HEX128_RE = re.compile(r"^[0-9a-f]{128}$")

warnings_seen = []
class _Capture(logging.Handler):
    def emit(self, record):
        warnings_seen.append(record.getMessage())
logging.getLogger("api.routes_exec_api").addHandler(_Capture(level=logging.WARNING))


def tok(sub, identity, roles, tenant, clearance, actor_type="human"):
    p = AuthPrincipal(
        sub=sub, identity=identity, display_name=identity, roles=roles, tenant_id=tenant,
        clearance=clearance, actor_type=actor_type,
        agent_id=identity if actor_type == "agent" else None,
    )
    t, _, _ = create_access_token(p, ttl_seconds=900)
    return {"Authorization": f"Bearer {t}"}


NW, GX = "tn_northwind", "tn_globex"
PO_L1 = tok("u_po1", "alice@nw.example", ["process_owner"], NW, "L1")
PO_L2 = tok("u_po2", "paul@nw.example", ["process_owner"], NW, "L2")
SEC = tok("u_sec", "sec@nw.example", ["security_reviewer"], NW, "L3")
ADMIN = tok("u_adm", "admin@nw.example", ["admin"], NW, "L3")
PO_GX = tok("u_pog", "carol@gx.example", ["process_owner"], GX, "L1")
SEC_GX = tok("u_secg", "sec@gx.example", ["security_reviewer"], GX, "L3")
AGENT_L1 = tok("agt_nw_l1", "engine-nw-l1", ["agent"], NW, "L1", actor_type="agent")
AGENT_L2 = tok("agt_nw_l2", "engine-nw-l2", ["agent"], NW, "L2", actor_type="agent")
AGENT_GX = tok("agt_gx", "engine-gx", ["agent"], GX, "L3", actor_type="agent")

STEP_TEXT = {}


def fake_plan(filepath, override_sop_id=None, feedback_override=None, pre_extracted_text=None, *args, **kwargs):
    sid = override_sop_id or "SOP-FAKE"
    step = STEP_TEXT[os.path.basename(filepath)]
    return {
        "sop_id": sid, "is_executable": True, "confidence_score": 0.96, "confidence_level": "High",
        "raw_text": pre_extracted_text, "vlm_reports": [],
        "frontmatter": {
            "sop_id": sid, "title": f"V1 test {sid}", "category": "network", "platform": "system",
            "description": f"Hub API v1 test SOP {sid}.", "is_executable": True,
            "trigger_words": ["v1", sid.lower()],
            "steps": [{"step_number": 1, "step_type": "command", "sop_step_description": step,
                       "command": "Get-Date", "source_quote": step}],
        },
    }


def ingest(tenant, po, sop_id):
    fname = f"{sop_id.lower()}.txt"
    step = f"Check the clock for {sop_id}"
    STEP_TEXT[fname] = step
    path = os.path.join(ctx.tenant_uploads_dir(tenant), fname)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"Purpose: Verify host time for {sop_id}\n1. {step}\n")
    r = client.post("/api/uploads/ingest", headers=po, json={"filename": fname, "sop_id": sop_id})
    assert r.status_code == 200, r.text
    return r.json()


def approve(sec, task_id, adjusted=None):
    body = {"decision": "approve", "confirmed_classification": True}
    if adjusted:
        body.update({"adjusted_level": adjusted, "override_reason": "Contains internal security controls"})
    r = client.post(f"/api/governance/review-tasks/{task_id}/decision", headers=sec, json=body)
    assert r.status_code == 200, r.text


def publish(publisher, sop_id):
    return client.post(f"/api/governance/sops/{sop_id}/publish", headers=publisher, json={})


def ingest_approve_publish(tenant, po, sec, publisher, sop_id, adjusted=None):
    approve(sec, ingest(tenant, po, sop_id)["task_id"], adjusted)
    r = publish(publisher, sop_id)
    assert r.status_code == 200, r.text
    return r.json()


def canon_path(sop_id):
    hits = glob.glob(os.path.join(ctx.SOPS_DIR, "**", f"{sop_id}.canonical.json"), recursive=True)
    return hits[0] if hits else None


def engine_canonical_bytes(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def independent_verify(data, sig_hex, pub_hex):
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(pub_hex)).verify(bytes.fromhex(sig_hex), engine_canonical_bytes(data))
        return True
    except InvalidSignature:
        return False


AUDIT_LOG = os.path.abspath(get_auth_audit_log_path())


def snapshot(root):
    out = {}
    for dirpath, _, files in os.walk(root):
        for fn in files:
            p = os.path.abspath(os.path.join(dirpath, fn))
            if p == AUDIT_LOG:
                continue
            st = os.stat(p)
            out[p] = (st.st_mtime_ns, st.st_size)
    return out


def audit_events(event):
    if not os.path.exists(AUDIT_LOG):
        return []
    with open(AUDIT_LOG, "r", encoding="utf-8") as f:
        return [e for e in (json.loads(l) for l in f if l.strip()) if e["event"] == event]


def check_reference(ref):
    assert set(ref) == REF_KEYS, sorted(ref)
    assert SOP_ID_RE.fullmatch(ref["sop_id"]), ref
    assert SEMVER_RE.fullmatch(ref["version"]), ref
    assert HEX64_RE.fullmatch(ref["canonical_hash"]), ref
    assert 3 <= len(ref["title"]) <= 200, ref
    assert ref["classification"] in {"INTERNAL", "CONFIDENTIAL", "RESTRICTED"}, ref
    assert 3 <= len(ref["tenant_id"]) <= 64, ref
    assert ref["description"] is None or isinstance(ref["description"], str)
    assert isinstance(ref["trigger_words"], list) and all(isinstance(t, str) for t in ref["trigger_words"])
    assert isinstance(ref["required_entities"], list)
    assert ref["category"] is None or isinstance(ref["category"], str)
    assert ref["source_format"] is None or isinstance(ref["source_format"], str)


examples = {}

with patch.object(routes_ingestion.jit_converter, "plan_okf_from_raw", side_effect=fake_plan):
    # --- Setup: published SOPs across tenants & tiers, one draft, one non-engine id ---
    ingest_approve_publish(NW, PO_L1, SEC, PO_L1, "SOP-V1-ALPHA")
    ingest_approve_publish(NW, PO_L1, SEC, PO_L2, "SOP-V1-SECRET", adjusted="L2")
    ingest_approve_publish(NW, PO_L1, SEC, PO_L1, "SOP-V1-RETIRE")
    ingest_approve_publish(NW, PO_L1, SEC, PO_L1, "KB-BADID-1")
    ingest_approve_publish(GX, PO_GX, SEC_GX, PO_GX, "SOP-V1-GLOBEX")
    ingest(NW, PO_L1, "SOP-V1-DRAFT")

    # --- f) publish without the signing key fails closed and writes nothing; with the key it signs ---
    approve(SEC, ingest(NW, PO_L1, "SOP-V1-SIGNED")["task_id"])
    for k in KEY_ENV:
        os.environ.pop(k, None)
    r_nokey = publish(PO_L1, "SOP-V1-SIGNED")
    assert r_nokey.status_code == 503 and r_nokey.json()["error_code"] == "signing_key_unavailable", r_nokey.text
    assert canon_path("SOP-V1-SIGNED") is None, "canonical JSON written without a signing key"
    assert not glob.glob(os.path.join(ctx.SOPS_DIR, "**", "SOP-V1-SIGNED.*"), recursive=True), "files written without a key"
    jobs = {j["sop_id"]: j for j in client.get("/api/governance/jobs", headers=PO_L1).json()["jobs"]}
    assert jobs["SOP-V1-SIGNED"]["current_state"] == "approved", jobs["SOP-V1-SIGNED"]
    os.environ.update(KEY_ENV)
    assert publish(PO_L1, "SOP-V1-SIGNED").status_code == 200
    signed_canon = canon_path("SOP-V1-SIGNED")
    sidecar_path = signed_canon[: -len(".canonical.json")] + ".signature.json"
    with open(sidecar_path, "r", encoding="utf-8") as f:
        sidecar = json.load(f)
    with open(signed_canon, "r", encoding="utf-8") as f:
        signed_data = json.load(f)
    assert set(sidecar) == {"sop_id", "version", "canonical_sha256", "ed25519_signature", "key_id", "signed_at"}, sidecar
    assert sidecar["sop_id"] == "SOP-V1-SIGNED" and sidecar["version"] == "1.0.0"
    assert sidecar["key_id"] == KEY_ENV["ELONE_HUB_ED25519_KEY_ID"]
    assert sidecar["canonical_sha256"] == hashlib.sha256(engine_canonical_bytes(signed_data)).hexdigest()
    assert HEX128_RE.fullmatch(sidecar["ed25519_signature"])
    assert independent_verify(signed_data, sidecar["ed25519_signature"], TEST_PUBLIC_KEY_HEX)

    # --- h) snapshot: endpoints 1, 2, 3, 5 and GET sop-requests write nothing ---
    before_reads = snapshot(ctx.KB_DIR)

    # --- a) list: only published, own tenant, at/below clearance, SOPReference keys only ---
    r_list = client.get("/api/v1/sops", headers={**AGENT_L1, "X-Tenant-ID": NW, "Accept": "application/json"})
    assert r_list.status_code == 200, r_list.text
    assert set(r_list.json()) == {"sops"}
    l1_ids = [s["sop_id"] for s in r_list.json()["sops"]]
    assert sorted(l1_ids) == ["SOP-V1-ALPHA", "SOP-V1-RETIRE", "SOP-V1-SIGNED"], l1_ids
    for ref in r_list.json()["sops"]:
        check_reference(ref)
        assert ref["tenant_id"] == NW and ref["classification"] == "INTERNAL", ref
    examples["GET /api/v1/sops"] = {"status_code": 200, "body": r_list.json()}
    l2_ids = {s["sop_id"]: s for s in client.get("/api/v1/sops", headers=AGENT_L2).json()["sops"]}
    assert set(l2_ids) == {"SOP-V1-ALPHA", "SOP-V1-RETIRE", "SOP-V1-SIGNED", "SOP-V1-SECRET"}, sorted(l2_ids)
    assert l2_ids["SOP-V1-SECRET"]["classification"] == "CONFIDENTIAL"
    assert [s["sop_id"] for s in client.get("/api/v1/sops", headers=AGENT_GX).json()["sops"]] == ["SOP-V1-GLOBEX"]

    # --- b) get: exact shape; signature verifies with the key from /signing-keys ---
    r_keys = client.get("/api/v1/exec/signing-keys", headers=AGENT_L1)
    assert r_keys.status_code == 200, r_keys.text
    assert r_keys.json() == {"keys": [{"key_id": KEY_ENV["ELONE_HUB_ED25519_KEY_ID"], "public_key_hex": TEST_PUBLIC_KEY_HEX, "algorithm": "Ed25519"}]}
    examples["GET /api/v1/exec/signing-keys"] = {"status_code": 200, "body": r_keys.json()}
    pub_hex = r_keys.json()["keys"][0]["public_key_hex"]

    r_get = client.get("/api/v1/sops/SOP-V1-ALPHA", headers={**AGENT_L1, "X-Tenant-ID": NW})
    assert r_get.status_code == 200, r_get.text
    g = r_get.json()
    assert set(g) == GET_KEYS, sorted(g)
    assert "public_key" not in r_get.text
    check_reference(g["sop"])
    assert g["sop"] == next(s for s in r_list.json()["sops"] if s["sop_id"] == "SOP-V1-ALPHA")
    with open(canon_path("SOP-V1-ALPHA"), "r", encoding="utf-8") as f:
        assert g["body_json"] == json.load(f), "body_json differs from the stored canonical JSON"
    assert g["status"] == "PUBLISHED" and g["key_id"] == KEY_ENV["ELONE_HUB_ED25519_KEY_ID"]
    assert g["canonical_sha256"] == g["sop"]["canonical_hash"] == hashlib.sha256(engine_canonical_bytes(g["body_json"])).hexdigest()
    assert HEX128_RE.fullmatch(g["ed25519_signature"])
    assert independent_verify(g["body_json"], g["ed25519_signature"], pub_hex), "signature does not verify"
    tampered_copy = json.loads(json.dumps(g["body_json"]))
    tampered_copy["title"] += "!"
    assert not independent_verify(tampered_copy, g["ed25519_signature"], pub_hex)
    signed_at = datetime.datetime.fromisoformat(g["signed_at"].replace("Z", "+00:00"))
    assert signed_at.utcoffset() == datetime.timedelta(0)
    assert g["sop"]["version"] == "1.0.0" and g["sop"]["trigger_words"] == ["v1", "sop-v1-alpha"], g["sop"]
    examples["GET /api/v1/sops/{sop_id}"] = {"status_code": 200, "body": g}

    # --- d) isolation & auth ---
    assert client.get("/api/v1/sops/SOP-V1-ALPHA", headers=AGENT_GX).status_code == 404
    assert client.get("/api/v1/sops/SOP-V1-ALPHA/status", headers=AGENT_GX).status_code == 404
    r_gx_glx = client.get("/api/v1/sops/SOP-V1-GLOBEX", headers=AGENT_L1)
    assert r_gx_glx.status_code == 404 and "SOP-V1-GLOBEX" in r_gx_glx.text and r_gx_glx.json()["error_code"] == "not_found"
    assert client.get("/api/v1/sops/SOP-V1-NOPE", headers=AGENT_L1).json() == {"error": "SOP 'SOP-V1-NOPE' not found.", "error_code": "not_found"}
    r_clr = client.get("/api/v1/sops/SOP-V1-SECRET", headers=AGENT_L1)
    assert r_clr.status_code == 403 and r_clr.json()["error_code"] == "insufficient_clearance", r_clr.text
    assert client.get("/api/v1/sops/SOP-V1-SECRET", headers=AGENT_L2).status_code == 200
    for path in ("/api/v1/sops", "/api/v1/sops/SOP-V1-ALPHA", "/api/v1/sops/SOP-V1-ALPHA/status", "/api/v1/exec/signing-keys"):
        assert client.get(path).status_code == 401, path
        assert client.get(path, headers=PO_L1).status_code == 403, path
        assert client.get(path, headers=ADMIN).status_code == 403, path
        r_mis = client.get(path, headers={**AGENT_L1, "X-Tenant-ID": GX})
        assert r_mis.status_code == 403 and r_mis.json()["error_code"] == "tenant_mismatch", (path, r_mis.text)
    # Client mTLS headers are not trusted: they change nothing
    assert client.get("/api/v1/sops/SOP-V1-SECRET", headers={**AGENT_L1, "X-Client-Cert-Thumbprint": "trusted"}).status_code == 403
    assert client.get("/api/v1/sops", headers={"X-Client-Cert-Thumbprint": "trusted"}).status_code == 401

    # --- e) status matches get ---
    r_st = client.get("/api/v1/sops/SOP-V1-ALPHA/status", headers=AGENT_L1)
    assert r_st.status_code == 200, r_st.text
    assert r_st.json() == {"sop_id": "SOP-V1-ALPHA", "version": "1.0.0", "canonical_hash": g["canonical_sha256"], "status": "PUBLISHED"}
    examples["GET /api/v1/sops/{sop_id}/status"] = {"status_code": 200, "body": r_st.json()}

    # --- i) non-engine sop_id: left out of the list, 404 on get, warned once ---
    assert "KB-BADID-1" not in l1_ids
    assert client.get("/api/v1/sops/KB-BADID-1", headers=AGENT_L1).status_code == 404
    assert client.get("/api/v1/sops/KB-BADID-1/status", headers=AGENT_L1).status_code == 404
    client.get("/api/v1/sops", headers=AGENT_L1)
    assert sum("KB-BADID-1" in w for w in warnings_seen) == 1, warnings_seen

    # GET sop-requests is read-only too
    assert client.get("/api/v1/exec/sop-requests", headers=PO_L1).json() == {"requests": []}

    after_reads = snapshot(ctx.KB_DIR)
    assert after_reads == before_reads, {
        "changed": sorted(p for p in after_reads if before_reads.get(p) != after_reads[p]),
        "removed": sorted(set(before_reads) - set(after_reads)),
    }
    # Every call was audited with the agent identity
    gets = audit_events("hub_api_v1_get")
    assert any(e["identity"] == "engine-nw-l1" and f"hash={g['canonical_sha256']}" in e["detail"] and "version=1.0.0" in e["detail"] for e in gets)
    assert audit_events("hub_api_v1_list") and audit_events("hub_api_v1_status") and audit_events("hub_api_v1_signing_keys")

    # --- g) sop-requests: stored, never touches SOPs; bad input 400; list for owner/admin only ---
    sops_before = snapshot(ctx.SOPS_DIR)
    good = {"issue_id": "INC-1001", "title": "Need a VPN reset SOP", "reason": "No SOP covers VPN profile resets.", "requester_id": "engine-run-42"}
    r_req = client.post("/api/v1/exec/sop-requests", headers={**AGENT_L1, "X-Tenant-ID": NW}, json=good)
    assert r_req.status_code == 200, r_req.text
    assert set(r_req.json()) == {"request_id", "status"} and r_req.json()["status"] == "RECEIVED"
    examples["POST /api/v1/exec/sop-requests"] = {"status_code": 200, "request": good, "body": r_req.json()}
    r_req2 = client.post("/api/v1/exec/sop-requests", headers=AGENT_L2, json={**good, "issue_id": "INC-1002"})
    assert r_req2.status_code == 200
    bad_bodies = [
        {**good, "title": "ab"},
        {**good, "title": "x" * 201},
        {**good, "issue_id": "I" * 65},
        {**good, "issue_id": ""},
        {**good, "reason": "r" * 2001},
        {**good, "requester_id": "q" * 129},
        {**good, "extra": "nope"},
        {k: v for k, v in good.items() if k != "reason"},
        {**good, "title": 123},
        ["not", "an", "object"],
    ]
    for bad in bad_bodies:
        r_bad = client.post("/api/v1/exec/sop-requests", headers=AGENT_L1, json=bad)
        assert r_bad.status_code == 400 and r_bad.json()["error_code"] == "invalid_request", (bad, r_bad.text)
    assert client.post("/api/v1/exec/sop-requests", headers={**AGENT_L1, "Content-Type": "application/json"}, content=b"{not json").status_code == 400
    assert client.post("/api/v1/exec/sop-requests", json=good).status_code == 401
    assert client.post("/api/v1/exec/sop-requests", headers=PO_L1, json=good).status_code == 403
    assert client.post("/api/v1/exec/sop-requests", headers={**AGENT_L1, "X-Tenant-ID": GX}, json=good).status_code == 403
    assert snapshot(ctx.SOPS_DIR) == sops_before, "sop-requests changed SOP files"
    assert not glob.glob(os.path.join(ctx.SOPS_DIR, "**", "*INC-100*"), recursive=True)

    after_post = snapshot(ctx.KB_DIR)
    changed = sorted(p for p in after_post if after_reads.get(p) != after_post[p])
    req_file = os.path.abspath(os.path.join(ctx.KB_DIR, "_requests", f"{NW}.jsonl"))
    assert changed == [req_file], changed
    with open(req_file, "r", encoding="utf-8") as f:
        stored = [json.loads(l) for l in f if l.strip()]
    assert [s["issue_id"] for s in stored] == ["INC-1001", "INC-1002"], stored
    assert stored[0]["tenant_id"] == NW and stored[0]["agent_identity"] == "engine-nw-l1" and stored[0]["received_at"]
    assert stored[0]["request_id"] == r_req.json()["request_id"]

    r_list_req = client.get("/api/v1/exec/sop-requests", headers=PO_L1)
    assert r_list_req.status_code == 200, r_list_req.text
    assert [x["issue_id"] for x in r_list_req.json()["requests"]] == ["INC-1002", "INC-1001"], r_list_req.json()
    examples["GET /api/v1/exec/sop-requests"] = {"status_code": 200, "body": r_list_req.json()}
    assert client.get("/api/v1/exec/sop-requests", headers=ADMIN).status_code == 200
    assert client.get("/api/v1/exec/sop-requests", headers=SEC).status_code == 403
    assert client.get("/api/v1/exec/sop-requests", headers=AGENT_L1).status_code == 403
    assert client.get("/api/v1/exec/sop-requests", headers=PO_GX).json() == {"requests": []}
    assert client.get("/api/v1/exec/sop-requests").status_code == 401

    # --- c) one changed character in the stored canonical JSON -> 409 integrity_failure ---
    with open(signed_canon, "r", encoding="utf-8") as f:
        raw = f.read()
    assert "V1 test SOP-V1-SIGNED" in raw
    with open(signed_canon, "w", encoding="utf-8") as f:
        f.write(raw.replace("V1 test SOP-V1-SIGNED", "V1 test SOP-V1-SIGNEd", 1))
    r_tamper = client.get("/api/v1/sops/SOP-V1-SIGNED", headers=AGENT_L1)
    assert r_tamper.status_code == 409 and r_tamper.json()["error_code"] == "integrity_failure", r_tamper.text
    assert "body_json" not in r_tamper.text
    assert client.get("/api/v1/sops/SOP-V1-SIGNED/status", headers=AGENT_L1).json()["error_code"] == "integrity_failure"
    assert "SOP-V1-SIGNED" not in [s["sop_id"] for s in client.get("/api/v1/sops", headers=AGENT_L1).json()["sops"]]
    assert any("sop_id=SOP-V1-SIGNED" in e["detail"] for e in audit_events("hub_api_v1_integrity_failure"))
    with open(sidecar_path, "r", encoding="utf-8") as f:
        assert json.load(f) == sidecar, "sidecar was rewritten at read time"
    # A forged sidecar (hash recomputed, signature kept) still fails: the signature is checked
    with open(signed_canon, "r", encoding="utf-8") as f:
        tampered_data = json.load(f)
    forged = dict(sidecar, canonical_sha256=hashlib.sha256(engine_canonical_bytes(tampered_data)).hexdigest())
    with open(sidecar_path, "w", encoding="utf-8") as f:
        json.dump(forged, f)
    assert client.get("/api/v1/sops/SOP-V1-SIGNED", headers=AGENT_L1).json()["error_code"] == "integrity_failure"

    # --- e) retired playbook -> DEACTIVATED; admin-deleted SOP -> 404 ---
    retire_md = canon_path("SOP-V1-RETIRE")[: -len(".canonical.json")] + ".md"
    os.remove(retire_md)
    r_deact = client.get("/api/v1/sops/SOP-V1-RETIRE/status", headers=AGENT_L1)
    assert r_deact.status_code == 200 and r_deact.json()["status"] == "DEACTIVATED", r_deact.text
    assert client.get("/api/v1/sops/SOP-V1-RETIRE", headers=AGENT_L1).status_code == 404
    assert "SOP-V1-RETIRE" not in [s["sop_id"] for s in client.get("/api/v1/sops", headers=AGENT_L1).json()["sops"]]

    del_res = client.request("DELETE", "/api/sops/SOP-V1-ALPHA", headers=ADMIN, json={"reason": "retire"})
    assert del_res.status_code == 200, del_res.text
    assert client.get("/api/v1/sops/SOP-V1-ALPHA/status", headers=AGENT_L1).status_code == 404
    assert client.get("/api/v1/sops/SOP-V1-ALPHA", headers=AGENT_L1).status_code == 404

    # --- signing key missing at read time: fail closed (no unverified SOPs served) ---
    for k in KEY_ENV:
        os.environ.pop(k, None)
    r_nokey_get = client.get("/api/v1/sops/SOP-V1-SECRET", headers=AGENT_L2)
    assert r_nokey_get.status_code == 503 and r_nokey_get.json()["error_code"] == "signing_key_unavailable", r_nokey_get.text
    assert client.get("/api/v1/sops", headers=AGENT_L2).status_code == 503
    os.environ.update(KEY_ENV)

with open(os.environ["EXAMPLES_OUT"], "w", encoding="utf-8") as f:
    json.dump(examples, f, indent=2, sort_keys=True)

print("ALL_HUB_API_V1_ASSERTIONS_PASSED")
'''


def _shape(value):
    """Structure of a JSON value (keys and types), ignoring concrete values."""
    if isinstance(value, dict):
        return {k: _shape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_shape(value[0])] if value else []
    return type(value).__name__


class TestHubApiV1(unittest.TestCase):
    def test_read_only_signed_api_for_execution_engine(self):
        private_key = Ed25519PrivateKey.generate()
        private_hex = private_key.private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
        ).hex()
        public_hex = private_key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        ).hex()

        with tempfile.TemporaryDirectory() as tmpdir:
            driver_path = os.path.join(tmpdir, "run_hub_api_v1_driver.py")
            with open(driver_path, "w", encoding="utf-8") as f:
                f.write(_SUBPROCESS_DRIVER)
            kb_dir = os.path.join(tmpdir, "kb")
            os.makedirs(kb_dir)
            examples_out = os.path.join(tmpdir, "examples.json")

            env = dict(os.environ)
            env.update({
                "ELONE_KB_DIR": kb_dir,
                "ELONE_BACKEND_DIR": BACKEND_DIR,
                "ELONE_ALLOW_INSECURE_DEV_KEY": "1",
                "ELONE_HUB_ED25519_PRIVATE_KEY": private_hex,
                "ELONE_HUB_ED25519_KEY_ID": "test-key-1",
                "TEST_PUBLIC_KEY_HEX": public_hex,
                "EXAMPLES_OUT": examples_out,
            })
            env.pop("ELONE_AUTH_AUDIT_LOG_PATH", None)

            proc = subprocess.run([sys.executable, driver_path], capture_output=True, text=True, env=env, timeout=180)
            self.assertEqual(
                proc.returncode, 0,
                f"Hub API v1 driver failed (exit {proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            self.assertIn("ALL_HUB_API_V1_ASSERTIONS_PASSED", proc.stdout)

            with open(examples_out, "r", encoding="utf-8") as f:
                live = json.load(f)

        # The committed contract fixture must have the same structure as the live responses.
        with open(FIXTURE_PATH, "r", encoding="utf-8") as f:
            fixture = json.load(f)
        self.assertEqual(sorted(fixture), sorted(live))
        for endpoint in live:
            self.assertEqual(_shape(fixture[endpoint]), _shape(live[endpoint]), endpoint)


if __name__ == "__main__":
    unittest.main(verbosity=2)
