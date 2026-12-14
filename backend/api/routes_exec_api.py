"""
Execution Engine API v1 (read-only, Ed25519-signed)
===================================================
Serves ONLY published, signed SOPs to the Execution Engine, matching the engine's client contract:

  GET  /api/v1/sops                    -> {"sops": [SOPReference, ...]}
  GET  /api/v1/sops/{sop_id}           -> {"sop", "body_json", "canonical_sha256", "ed25519_signature",
                                           "key_id", "status", "signed_at"}
  GET  /api/v1/sops/{sop_id}/status    -> {"sop_id", "version", "canonical_hash", "status"}
  POST /api/v1/exec/sop-requests       -> {"request_id", "status": "RECEIVED"}   (stores a request only)
  GET  /api/v1/exec/sop-requests       -> {"requests": [...]}                     (process_owner/admin)
  GET  /api/v1/exec/signing-keys       -> {"keys": [{"key_id", "public_key_hex", "algorithm"}]}

Tenant and clearance come only from the token. SOP endpoints never write SOP files, never re-sign,
and verify the stored Ed25519 signature before answering (409 integrity_failure on any mismatch).
"""

import datetime
import glob
import json
import logging
import os
import re
import threading
import uuid
from typing import Any, Dict, List, Optional, Tuple

import frontmatter
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from api.context import KB_DIR, SOPS_DIR, resolve_sop_access_meta, _build_canonical_meta_map
from auth.dependencies import AuthAccessError, authenticate_request, get_client_ip, log_auth_event
from auth.models import AuthPrincipal, ROLE_ADMIN, ROLE_AGENT, ROLE_PROCESS_OWNER
from agents.a6_hub.retrieval_catalog import normalize_clearance
from utils.ed25519_signing import (
    ALGORITHM,
    SigningKey,
    SigningKeyUnavailable,
    canonical_hash,
    load_signing_key,
    semver_from_hub_version,
    sidecar_path_for,
    verify,
)

_log = logging.getLogger(__name__)

ENGINE_SOP_ID_RE = re.compile(r"^SOP-[A-Z0-9][A-Za-z0-9_-]{2,47}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_CLASSIFICATION_BY_LEVEL = {"L0": "INTERNAL", "L1": "INTERNAL", "L2": "CONFIDENTIAL", "L3": "RESTRICTED"}
_INACTIVE_STATES = {"deactivated", "archived", "soft_deleted"}
_REQUEST_FIELDS = {"issue_id": (1, 64), "title": (3, 200), "reason": (0, 2000), "requester_id": (1, 128)}
_REQUESTS_DIR = os.path.join(KB_DIR, "_requests")
_TENANT_FILE_RE = re.compile(r"[^A-Za-z0-9_-]")

_warned: set = set()
_warned_lock = threading.Lock()
_requests_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _error(message: str, error_code: str, status_code: int) -> JSONResponse:
    return JSONResponse({"error": message, "error_code": error_code}, status_code=status_code)


def _warn_once(sop_id: str, reason: str) -> None:
    key = (sop_id, reason)
    with _warned_lock:
        if key in _warned:
            return
        _warned.add(key)
    _log.warning("hub_api_v1: SOP '%s' is not served to the execution engine: %s", sop_id, reason)


def _audit(request: Request, principal: AuthPrincipal, event: str, status: str = "ok", detail: str = "") -> None:
    log_auth_event(
        event,
        identity=principal.identity, sub=principal.sub, roles=principal.roles,
        tenant_id=principal.tenant_id, clearance=principal.clearance,
        actor_type=principal.actor_type, client_ip=get_client_ip(request), path=str(request.url.path),
        status=status, detail=(detail or None) and detail[:1000],
    )


def _authenticate(request: Request, *, agent: bool) -> AuthPrincipal:
    if agent:
        principal = authenticate_request(request, allowed_roles=(ROLE_AGENT,), human_only=False, check_csrf=False)
    else:
        principal = authenticate_request(
            request, allowed_roles=(ROLE_PROCESS_OWNER, ROLE_ADMIN), human_only=True, check_csrf=False,
        )
    header_tenant = request.headers.get("x-tenant-id")
    if header_tenant is not None and header_tenant.strip() != principal.tenant_id:
        _audit(request, principal, "access_denied", status="denied", detail="tenant_header_mismatch")
        raise AuthAccessError(403, "X-Tenant-ID does not match the token's tenant.", "tenant_mismatch")
    return principal


class _SopRecord:
    """A canonical SOP on disk plus its access metadata (read-only)."""

    def __init__(self, path: str, data: Dict[str, Any], meta: Dict[str, Any]):
        self.canonical_path = path
        self.data = data
        self.stem = os.path.basename(path)[: -len(".canonical.json")]
        self.sop_id = str(data.get("sop_id") or "")
        self.category = os.path.basename(os.path.dirname(path))
        self.playbook_path = os.path.join(os.path.dirname(path), f"{self.stem}.md")
        self.tenant_id = str(meta.get("tenant_id") or "")
        self.level = normalize_clearance(meta.get("classification_level") or "L1")
        self.state = str((data.get("lifecycle") or {}).get("state") or "").lower()
        self.version = semver_from_hub_version(data.get("version"))

    @property
    def playbook_exists(self) -> bool:
        return os.path.isfile(self.playbook_path)

    @property
    def is_published(self) -> bool:
        return self.state == "published" and self.playbook_exists


def _canonical_paths(sop_id: Optional[str] = None) -> List[str]:
    pattern = f"{sop_id}.canonical.json" if sop_id else "*.canonical.json"
    paths = glob.glob(os.path.join(SOPS_DIR, "**", pattern), recursive=True)
    if sop_id:
        paths = [p for p in paths if os.path.basename(p) == f"{sop_id}.canonical.json"]
    return sorted(paths)


def _read_record(path: str, canonical_map: Optional[Dict[str, Dict[str, Any]]] = None) -> Optional[_SopRecord]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as _exc:
        _log.warning("hub_api_v1: canonical SOP could not be read, skipping it (%s: %s)", type(_exc).__name__, _exc)
        return None
    if not isinstance(data, dict):
        return None
    stem = os.path.basename(path)[: -len(".canonical.json")]
    sop_id = str(data.get("sop_id") or stem)
    meta = resolve_sop_access_meta(sop_id, canonical_map=canonical_map, frontmatter=data)
    return _SopRecord(path, data, meta)


def _string_list(value: Any) -> List[str]:
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str) and v.strip()]


def _sop_reference(rec: _SopRecord, content_hash: str) -> Optional[Dict[str, Any]]:
    """Builds the engine SOPReference; returns None (and warns once) if the Hub data does not fit the contract."""
    sop_id = rec.sop_id
    if sop_id != rec.stem:
        _warn_once(sop_id or rec.stem, "sop_id inside the canonical JSON does not match its file name")
        return None
    if not ENGINE_SOP_ID_RE.fullmatch(sop_id):
        _warn_once(sop_id, "sop_id does not match the engine pattern ^SOP-[A-Z0-9][A-Za-z0-9_-]{2,47}$")
        return None
    if rec.version is None:
        _warn_once(sop_id, "canonical version is not an integer")
        return None
    title = rec.data.get("title")
    if not isinstance(title, str) or not 3 <= len(title) <= 200:
        _warn_once(sop_id, "title is missing or not 3-200 characters")
        return None
    if not 3 <= len(rec.tenant_id) <= 64:
        _warn_once(sop_id, "tenant_id is not 3-64 characters")
        return None
    classification = _CLASSIFICATION_BY_LEVEL.get(rec.level)
    if classification is None:
        _warn_once(sop_id, f"unknown classification level '{rec.level}'")
        return None

    purpose = rec.data.get("purpose")
    description = purpose.get("text") if isinstance(purpose, dict) else None
    source = rec.data.get("source")
    source_format = source.get("detected_type") if isinstance(source, dict) else None

    trigger_words: List[str] = []
    try:
        trigger_words = _string_list(frontmatter.load(rec.playbook_path).metadata.get("trigger_words"))
    except Exception as _exc:
        _log.debug("hub_api_v1: playbook trigger words unavailable for %s (%s: %s)", sop_id, type(_exc).__name__, _exc)

    return {
        "sop_id": sop_id,
        "version": rec.version,
        "canonical_hash": content_hash,
        "title": title,
        "classification": classification,
        "tenant_id": rec.tenant_id,
        "description": description if isinstance(description, str) and description.strip() else None,
        "trigger_words": trigger_words,
        "required_entities": [],
        "category": rec.category or None,
        "source_format": source_format if isinstance(source_format, str) and source_format.strip() else None,
    }


def _verify_integrity(rec: _SopRecord, key: SigningKey) -> Tuple[Optional[Dict[str, Any]], str, str]:
    """Returns (sidecar, computed_hash, failure_reason); failure_reason is '' when the SOP verifies."""
    computed = canonical_hash(rec.data)
    sidecar_path = sidecar_path_for(rec.canonical_path)
    if not os.path.isfile(sidecar_path):
        return None, computed, "signature sidecar missing"
    try:
        with open(sidecar_path, "r", encoding="utf-8") as f:
            sidecar = json.load(f)
    except Exception as _exc:
        return None, computed, f"signature sidecar unreadable ({type(_exc).__name__})"
    if not isinstance(sidecar, dict):
        return None, computed, "signature sidecar is not a JSON object"
    if sidecar.get("sop_id") != rec.sop_id:
        return sidecar, computed, "sidecar sop_id mismatch"
    if sidecar.get("version") != rec.version:
        return sidecar, computed, "sidecar version mismatch"
    if sidecar.get("canonical_sha256") != computed:
        return sidecar, computed, "canonical hash mismatch"
    if sidecar.get("key_id") != key.key_id:
        return sidecar, computed, "signed with an unknown key_id"
    if not isinstance(sidecar.get("signed_at"), str) or not sidecar.get("signed_at"):
        return sidecar, computed, "sidecar signed_at missing"
    if not verify(rec.data, sidecar.get("ed25519_signature"), key.public_key_hex):
        return sidecar, computed, "Ed25519 signature does not verify"
    return sidecar, computed, ""


def _integrity_failure(request: Request, principal: AuthPrincipal, rec: _SopRecord, computed: str, reason: str) -> JSONResponse:
    _log.error("hub_api_v1: integrity failure for %s: %s", rec.sop_id, reason)
    _audit(
        request, principal, "hub_api_v1_integrity_failure", status="rejected",
        detail=f"sop_id={rec.sop_id};version={rec.version};hash={computed};tenant={rec.tenant_id};reason={reason}",
    )
    return _error(
        f"SOP '{rec.sop_id}' failed integrity verification and cannot be served.",
        "integrity_failure",
        409,
    )


def _signing_key_or_error(request: Request, principal: AuthPrincipal, event: str):
    try:
        return load_signing_key(), None
    except SigningKeyUnavailable as e:
        _log.error("hub_api_v1: %s", e)
        _audit(request, principal, event, status="error", detail="signing_key_unavailable")
        return None, _error("The Hub signing key is not configured; signed SOPs cannot be served.", "signing_key_unavailable", 503)


def _not_found(request: Request, principal: AuthPrincipal, event: str, sop_id: str, why: str) -> JSONResponse:
    _audit(request, principal, event, status="denied", detail=f"sop_id={sop_id};not_found:{why}")
    return _error(f"SOP '{sop_id}' not found.", "not_found", 404)


def _resolve_single(request: Request, principal: AuthPrincipal, event: str, sop_id: str):
    """Locates one SOP for the caller: (record, None) or (None, error response). Tenant first (404), then clearance (403)."""
    if not ENGINE_SOP_ID_RE.fullmatch(sop_id or ""):
        # Only glob for ids that are safe file names; warn once when a Hub SOP exists under an id the engine cannot use.
        if _SAFE_ID_RE.fullmatch(sop_id or "") and _canonical_paths(sop_id):
            _warn_once(sop_id, "sop_id does not match the engine pattern ^SOP-[A-Z0-9][A-Za-z0-9_-]{2,47}$")
        return None, _not_found(request, principal, event, sop_id, "id_pattern")
    paths = _canonical_paths(sop_id)
    if not paths:
        return None, _not_found(request, principal, event, sop_id, "no_record")
    if len(paths) > 1:
        rec = _read_record(paths[0])
        if rec is None or rec.tenant_id != principal.tenant_id:
            return None, _not_found(request, principal, event, sop_id, "tenant")
        return None, _integrity_failure(request, principal, rec, canonical_hash(rec.data), "more than one canonical record for this sop_id")
    rec = _read_record(paths[0])
    if rec is None:
        return None, _not_found(request, principal, event, sop_id, "unreadable")
    if rec.tenant_id != principal.tenant_id:
        return None, _not_found(request, principal, event, sop_id, "tenant")
    if not principal.can_access_tier(rec.level):
        _audit(request, principal, event, status="denied", detail=f"sop_id={sop_id};insufficient_clearance:required={rec.level}")
        return None, _error(
            f"Access denied: Insufficient clearance. Resource requires {rec.level}, caller has {principal.clearance}.",
            "insufficient_clearance",
            403,
        )
    return rec, None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

async def api_v1_list_sops(request: Request):
    principal = _authenticate(request, agent=True)
    key, err = _signing_key_or_error(request, principal, "hub_api_v1_list")
    if err:
        return err

    canonical_map = _build_canonical_meta_map()
    refs: List[Dict[str, Any]] = []
    for path in _canonical_paths():
        rec = _read_record(path, canonical_map=canonical_map)
        if rec is None or not rec.is_published:
            continue
        if rec.tenant_id != principal.tenant_id or not principal.can_access_tier(rec.level):
            continue
        if not ENGINE_SOP_ID_RE.fullmatch(rec.sop_id):
            _warn_once(rec.sop_id or rec.stem, "sop_id does not match the engine pattern ^SOP-[A-Z0-9][A-Za-z0-9_-]{2,47}$")
            continue
        _, computed, failure = _verify_integrity(rec, key)
        if failure:
            _log.error("hub_api_v1: integrity failure for %s: %s (left out of the list)", rec.sop_id, failure)
            _audit(
                request, principal, "hub_api_v1_integrity_failure", status="rejected",
                detail=f"sop_id={rec.sop_id};version={rec.version};hash={computed};tenant={rec.tenant_id};reason={failure}",
            )
            continue
        ref = _sop_reference(rec, computed)
        if ref is not None:
            refs.append(ref)

    refs.sort(key=lambda r: r["sop_id"])
    _audit(
        request, principal, "hub_api_v1_list",
        detail=f"tenant={principal.tenant_id};count={len(refs)};sops=" + ",".join(
            f"{r['sop_id']}@{r['version']}:{r['canonical_hash']}" for r in refs
        ),
    )
    return JSONResponse({"sops": refs})


async def api_v1_get_sop(request: Request):
    principal = _authenticate(request, agent=True)
    sop_id = request.path_params.get("sop_id") or ""
    rec, err = _resolve_single(request, principal, "hub_api_v1_get", sop_id)
    if err:
        return err
    if not rec.is_published:
        return _not_found(request, principal, "hub_api_v1_get", sop_id, "not_published")
    key, err = _signing_key_or_error(request, principal, "hub_api_v1_get")
    if err:
        return err
    sidecar, computed, failure = _verify_integrity(rec, key)
    if failure:
        return _integrity_failure(request, principal, rec, computed, failure)
    ref = _sop_reference(rec, computed)
    if ref is None:
        return _not_found(request, principal, "hub_api_v1_get", sop_id, "contract_mismatch")

    _audit(
        request, principal, "hub_api_v1_get",
        detail=f"sop_id={rec.sop_id};version={rec.version};hash={computed};tenant={rec.tenant_id}",
    )
    return JSONResponse({
        "sop": ref,
        "body_json": rec.data,
        "canonical_sha256": computed,
        "ed25519_signature": sidecar["ed25519_signature"],
        "key_id": sidecar["key_id"],
        "status": "PUBLISHED",
        "signed_at": sidecar["signed_at"],
    })


async def api_v1_sop_status(request: Request):
    principal = _authenticate(request, agent=True)
    sop_id = request.path_params.get("sop_id") or ""
    rec, err = _resolve_single(request, principal, "hub_api_v1_status", sop_id)
    if err:
        return err
    if rec.version is None or rec.sop_id != rec.stem:
        return _not_found(request, principal, "hub_api_v1_status", sop_id, "contract_mismatch")

    if rec.is_published:
        key, err = _signing_key_or_error(request, principal, "hub_api_v1_status")
        if err:
            return err
        _, computed, failure = _verify_integrity(rec, key)
        if failure:
            return _integrity_failure(request, principal, rec, computed, failure)
        status = "PUBLISHED"
    else:
        was_published = bool((rec.data.get("lifecycle") or {}).get("published_at")) or os.path.isfile(
            sidecar_path_for(rec.canonical_path)
        )
        retired = (rec.state == "published" and not rec.playbook_exists) or rec.state in _INACTIVE_STATES
        if not (was_published and retired):
            return _not_found(request, principal, "hub_api_v1_status", sop_id, "not_published")
        computed = canonical_hash(rec.data)
        status = "DEACTIVATED"

    _audit(
        request, principal, "hub_api_v1_status",
        detail=f"sop_id={rec.sop_id};version={rec.version};hash={computed};tenant={rec.tenant_id};status={status}",
    )
    return JSONResponse({"sop_id": rec.sop_id, "version": rec.version, "canonical_hash": computed, "status": status})


async def api_v1_create_sop_request(request: Request):
    principal = _authenticate(request, agent=True)
    try:
        body = await request.json()
    except Exception:
        body = None
    problems = []
    if not isinstance(body, dict):
        problems.append("Body must be a JSON object.")
        body = {}
    extra = sorted(set(body) - set(_REQUEST_FIELDS))
    if extra:
        problems.append(f"Unknown field(s): {', '.join(extra)}.")
    for field, (lo, hi) in _REQUEST_FIELDS.items():
        val = body.get(field)
        if not isinstance(val, str):
            problems.append(f"'{field}' is required and must be a string.")
        elif len(val) > hi or len(val.strip()) < lo:
            problems.append(f"'{field}' must be {lo}-{hi} characters.")
    if problems:
        _audit(request, principal, "hub_api_v1_sop_request", status="rejected", detail="; ".join(problems))
        return JSONResponse({"error": problems[0], "error_code": "invalid_request", "errors": problems}, status_code=400)

    record = {
        "request_id": f"req_{uuid.uuid4().hex}",
        "status": "RECEIVED",
        "tenant_id": principal.tenant_id,
        "issue_id": body["issue_id"],
        "title": body["title"],
        "reason": body["reason"],
        "requester_id": body["requester_id"],
        "agent_identity": principal.identity,
        "agent_sub": principal.sub,
        "received_at": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    safe_tenant = _TENANT_FILE_RE.sub("_", principal.tenant_id) or "unknown"
    path = os.path.join(_REQUESTS_DIR, f"{safe_tenant}.jsonl")
    try:
        with _requests_lock:
            os.makedirs(_REQUESTS_DIR, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as e:
        _log.error("hub_api_v1: SOP request could not be stored (%s: %s)", type(e).__name__, e)
        _audit(request, principal, "hub_api_v1_sop_request", status="error", detail="storage_failed")
        return _error("The SOP request could not be stored.", "storage_failed", 500)

    _audit(
        request, principal, "hub_api_v1_sop_request",
        detail=f"request_id={record['request_id']};issue_id={record['issue_id']};tenant={principal.tenant_id}",
    )
    return JSONResponse({"request_id": record["request_id"], "status": "RECEIVED"})


async def api_v1_list_sop_requests(request: Request):
    principal = _authenticate(request, agent=False)
    safe_tenant = _TENANT_FILE_RE.sub("_", principal.tenant_id) or "unknown"
    path = os.path.join(_REQUESTS_DIR, f"{safe_tenant}.jsonl")
    items: List[Dict[str, Any]] = []
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    _log.warning("hub_api_v1: skipping an unreadable SOP request line in %s", os.path.basename(path))
                    continue
                if isinstance(rec, dict) and rec.get("tenant_id") == principal.tenant_id:
                    items.append(rec)
    items.reverse()
    items.sort(key=lambda r: str(r.get("received_at") or ""), reverse=True)
    _audit(request, principal, "hub_api_v1_sop_request_list", detail=f"tenant={principal.tenant_id};count={len(items)}")
    return JSONResponse({"requests": items})


async def api_v1_signing_keys(request: Request):
    principal = _authenticate(request, agent=True)
    try:
        key = load_signing_key()
        keys = [{"key_id": key.key_id, "public_key_hex": key.public_key_hex, "algorithm": ALGORITHM}]
    except SigningKeyUnavailable as e:
        _log.error("hub_api_v1: %s", e)
        keys = []
    _audit(request, principal, "hub_api_v1_signing_keys", detail=f"keys={','.join(k['key_id'] for k in keys)}")
    return JSONResponse({"keys": keys})


exec_api_router = APIRouter(tags=["Execution Engine API v1 (read-only, signed)"])
exec_api_router.add_api_route("/api/v1/sops", api_v1_list_sops, methods=["GET"], summary="List Published Signed SOPs (agent)")
exec_api_router.add_api_route("/api/v1/sops/{sop_id}/status", api_v1_sop_status, methods=["GET"], summary="Published SOP Status (agent)")
exec_api_router.add_api_route("/api/v1/sops/{sop_id}", api_v1_get_sop, methods=["GET"], summary="Get Published Signed SOP (agent)")
exec_api_router.add_api_route("/api/v1/exec/sop-requests", api_v1_create_sop_request, methods=["POST"], summary="Request a Missing/Improved SOP (agent)")
exec_api_router.add_api_route("/api/v1/exec/sop-requests", api_v1_list_sop_requests, methods=["GET"], summary="List SOP Requests (process_owner/admin)")
exec_api_router.add_api_route("/api/v1/exec/signing-keys", api_v1_signing_keys, methods=["GET"], summary="Hub Ed25519 Public Keys (agent)")

exec_api_routes = list(exec_api_router.routes)
