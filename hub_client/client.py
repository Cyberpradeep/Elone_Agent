"""Production Hub Client with mTLS Transport and OAuth2 Bearer Authentication.

Interacts with the Central SOP Governance Hub, enforcing:
- Bearer token authentication via OAuth2TokenManager (15m TTL, proactive 3m renewal).
- Mutual TLS (mTLS) certificate verification support.
- Cryptographic Ed25519 signature validation on all retrieved SOP payloads, using ONLY the
  pinned Hub key (ELONE_HUB_PUBLIC_KEY) and key id (ELONE_HUB_KEY_ID). A key sent inside a
  Hub response is ignored: a fake Hub could otherwise sign with its own key.
- Fail-closed status checks before step execution (Rule 5 & Edge Case 4).
- Strict multi-tenant isolation via tenant context headers.
"""

from datetime import datetime
import json
import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple
import requests

from agents.a1_understanding.sanitizer import SECRET_PATTERNS
from contracts.canonical import compute_canonical_hash
from contracts.sop import SOPClassificationEnum, SignedSOPPayload, SOPReference
from hub_client.crypto import verify_canonical_signature_or_raise, CryptographicVerificationError
from hub_client.token_manager import OAuth2TokenManager, TokenManagerError


CLASSIFICATION_LEVELS: Dict[SOPClassificationEnum, int] = {
    SOPClassificationEnum.INTERNAL: 1,
    SOPClassificationEnum.CONFIDENTIAL: 2,
    SOPClassificationEnum.RESTRICTED: 3,
}


class HubClientError(Exception):
    """Base exception for Governance Hub client operations."""
    pass


class HubAuthenticationError(HubClientError):
    """Raised when authentication with Hub fails (401)."""
    pass


class HubAuthorizationError(HubClientError):
    """Raised when access is denied or tenant isolation check fails (403)."""
    pass


class SOPNotFoundError(HubClientError):
    """Raised when the requested SOP ID does not exist in Hub (404)."""
    pass


class HubUnreachableError(HubClientError):
    """Raised when Hub is unreachable or network connection times out."""
    pass


class HubUnavailableError(HubUnreachableError):
    """Raised when the Hub answers 503: it is up but cannot serve signed SOPs right now."""
    pass


class SOPIntegrityError(CryptographicVerificationError):
    """Raised when the Hub reports 409 integrity_failure: the stored SOP failed its own checks."""
    pass


_SAFE_ERROR_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def _hub_error_code(response_data: Any) -> str:
    """The Hub's error_code if it is a plain identifier; Hub text is untrusted, never echoed raw."""
    code = response_data.get("error_code") if isinstance(response_data, dict) else None
    return code if isinstance(code, str) and _SAFE_ERROR_CODE_RE.match(code) else "unknown"


# Type signature for injectable HTTP transport: (method, path, headers, body) -> (status_code, response_dict)
TransportCallable = Callable[[str, str, Dict[str, str], Optional[Dict[str, Any]]], Tuple[int, Dict[str, Any]]]


def build_requests_mtls_transport(
    client_cert: Optional[Tuple[str, str]] = None,
    ca_cert: Optional[str] = None,
    timeout: float = 10.0,
) -> TransportCallable:
    """Create the real HTTP(S) transport backed by requests.

    Certificates are always verified (against ca_cert if given, else the system store);
    client_cert enables mTLS. Redirects are refused.
    """

    def _transport(
        method: str,
        url_path: str,
        headers: Dict[str, str],
        body: Optional[Dict[str, Any]],
    ) -> Tuple[int, Dict[str, Any]]:
        resp = requests.request(
            method=method,
            url=url_path,
            headers=headers,
            json=body,
            cert=client_cert,
            verify=ca_cert if ca_cert else True,
            timeout=timeout,
            allow_redirects=False,  # Never follow a redirect: the bearer token must not leave the Hub
        )
        try:
            data = resp.json() if resp.content else {}
        except ValueError:
            data = {"raw": resp.text}
        return resp.status_code, data

    return _transport


def check_sop_clearance_or_raise(
    classification: SOPClassificationEnum,
    requester_clearance: int,
) -> None:
    """Enforce Security Rule 3: requester clearance must meet or exceed SOP classification."""
    required_level = CLASSIFICATION_LEVELS.get(classification, 3)
    if requester_clearance < required_level:
        raise HubAuthorizationError(
            f"INSUFFICIENT_CLEARANCE: SOP classification '{classification.value}' "
            f"(level {required_level}) exceeds requester clearance {requester_clearance}"
        )


def scan_sop_payload_secrets_or_raise(sop_id: str, body_json: Dict[str, Any]) -> None:
    """Enforce Security Rule 8: engine runs its own secret scan on every fetched SOP."""
    serialized = json.dumps(body_json, default=str)
    for pattern, _ in SECRET_PATTERNS:
        if re.search(pattern, serialized):
            raise CryptographicVerificationError(
                f"SECRET_EXPOSED_IN_SOP: SOP '{sop_id}' contains unredacted secret/credential pattern; failing closed."
            )


class HubClient:
    """Production Governance Hub Client with OAuth2 and mTLS capabilities."""

    def __init__(
        self,
        base_url: str = "https://hub.internal",
        token_manager: Optional[OAuth2TokenManager] = None,
        client_cert: Optional[Tuple[str, str]] = None,
        ca_cert: Optional[str] = None,
        hub_public_key: Optional[str] = None,
        transport: Optional[TransportCallable] = None,
        timeout: float = 10.0,
        audit_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        hub_key_id: Optional[str] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.token_manager = token_manager or OAuth2TokenManager()
        self.client_cert = client_cert
        self.ca_cert = ca_cert
        # Pinned trust anchor: explicit arguments, else the environment. Never the response.
        self.hub_public_key = (hub_public_key or os.environ.get("ELONE_HUB_PUBLIC_KEY", "")).strip() or None
        self.hub_key_id = (hub_key_id or os.environ.get("ELONE_HUB_KEY_ID", "")).strip() or None
        # No silent mock fallback: without an injected transport the client talks to the real Hub.
        self._transport = transport if transport is not None else build_requests_mtls_transport(
            client_cert, ca_cert, timeout
        )
        self.timeout = timeout
        self.audit_callback = audit_callback
        self.fetch_audit_log: List[Dict[str, Any]] = []

    def _build_headers(self, tenant_id: Optional[str] = None) -> Dict[str, str]:
        """Construct secure request headers with Bearer token and tenant context."""
        try:
            token = self.token_manager.get_token()
        except TokenManagerError as e:
            raise HubAuthenticationError(f"Cannot authenticate with Hub: {e}") from e

        headers = {
            "Authorization": f"Bearer {token}",
            "User-Agent": "SOP-Execution-Engine/1.0",
            "Accept": "application/json",
        }
        if tenant_id:
            headers["X-Tenant-ID"] = tenant_id
        return headers

    def _dispatch(
        self, method: str, endpoint: str, tenant_id: Optional[str] = None, body: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Dispatch HTTP request through transport layer and handle HTTP error codes fail-closed."""
        headers = self._build_headers(tenant_id=tenant_id)
        url_path = f"{self.base_url}{endpoint}"

        try:
            status_code, response_data = self._transport(method, url_path, headers, body)
        except Exception as e:
            # Name the failure type only: exception text can carry URLs with credentials.
            raise HubUnreachableError(
                f"Failed to connect to Governance Hub for {endpoint}: {type(e).__name__}; failing closed"
            ) from e

        if status_code == 200:
            if not isinstance(response_data, dict):
                raise HubClientError(f"Hub returned a non-JSON-object body for {endpoint}; failing closed")
            return response_data
        code = _hub_error_code(response_data)
        if status_code == 401:
            raise HubAuthenticationError(
                f"Hub refused the engine's token (401 {code}) for {endpoint}: check ELONE_HUB_TOKEN"
            )
        if status_code == 403:
            raise HubAuthorizationError(
                f"Hub returned 403 Forbidden ({code}) for {endpoint}: wrong tenant or the agent token lacks permission"
            )
        if status_code == 404:
            raise SOPNotFoundError(f"Hub has no such resource for this tenant (404 {code}): {endpoint}")
        if status_code == 409:
            raise SOPIntegrityError(
                f"Hub reported an integrity failure (409 {code}) for {endpoint}: refusing this SOP"
            )
        if status_code == 503:
            raise HubUnavailableError(f"Hub is unavailable (503 {code}) for {endpoint}; failing closed")
        raise HubClientError(f"Hub request failed with status {status_code} ({code}) for {endpoint}; failing closed")

    def get_sop_by_id(
        self,
        sop_id: str,
        tenant_id: str,
        requester_clearance: Optional[int] = None,
    ) -> SignedSOPPayload:
        """Fetch signed SOP by ID, validating tenant, clearance, secret scan, and Ed25519 signature.

        The signature is checked only against the pinned key; any key in the response is ignored.
        """
        if not self.hub_public_key or not self.hub_key_id:
            raise CryptographicVerificationError(
                "HUB_KEY_NOT_CONFIGURED: set ELONE_HUB_PUBLIC_KEY and ELONE_HUB_KEY_ID; refusing to trust any SOP"
            )
        data = self._dispatch("GET", f"/api/v1/sops/{sop_id}", tenant_id=tenant_id)

        body_json = data.get("body_json") if "body_json" in data else data.get("payload")
        sig = data.get("ed25519_signature") or data.get("signature")
        pubkey = self.hub_public_key

        if not sig or body_json is None:
            raise CryptographicVerificationError(
                f"Hub response for SOP '{sop_id}' missing signature or body_json"
            )
        response_key_id = data.get("key_id")
        if response_key_id != self.hub_key_id:
            raise CryptographicVerificationError(
                f"HUB_KEY_ID_MISMATCH: SOP '{sop_id}' was signed with key id {response_key_id!r}, "
                f"expected the pinned key id {self.hub_key_id!r}"
            )

        # Verify hash match if provided
        expected_hash = data.get("canonical_sha256") or (data.get("sop", {}).get("canonical_hash"))
        if expected_hash:
            calculated_hash = compute_canonical_hash(body_json)
            if calculated_hash != expected_hash:
                raise CryptographicVerificationError(
                    f"Canonical hash mismatch for SOP '{sop_id}': expected '{expected_hash}', calculated '{calculated_hash}'"
                )

        verify_canonical_signature_or_raise(pubkey, sig, body_json, context=f"SOP '{sop_id}'")

        # Rule 8: Engine-side secret scan on every received SOP payload
        scan_sop_payload_secrets_or_raise(sop_id, body_json)

        canonical_sha256 = expected_hash or compute_canonical_hash(body_json)
        # Build validated SignedSOPPayload without extraneous transport metadata
        model_payload = {
            "sop": data.get("sop"),
            "body_json": body_json,
            "canonical_sha256": canonical_sha256,
            "ed25519_signature": sig,
            "key_id": self.hub_key_id,
            "status": data.get("status", "PUBLISHED"),
        }
        if "signed_at" in data:
            model_payload["signed_at"] = data["signed_at"]

        validated = SignedSOPPayload.model_validate(model_payload)

        # Rule 3: Requester clearance >= SOP classification
        if requester_clearance is not None:
            check_sop_clearance_or_raise(validated.sop.classification, requester_clearance)

        # Rule 9: Every SOP fetch is audited with SOP ID, version, and hash
        audit_entry = {
            "sop_id": validated.sop.sop_id,
            "version": validated.sop.version,
            "canonical_sha256": validated.canonical_sha256,
            "tenant_id": tenant_id,
            "fetched_at": datetime.utcnow().isoformat(),
        }
        self.fetch_audit_log.append(audit_entry)
        if self.audit_callback is not None:
            self.audit_callback(audit_entry)

        return validated

    def create_sop_request(
        self,
        tenant_id: str,
        issue_id: str,
        title: str,
        reason: str,
        requester_id: str,
    ) -> Dict[str, Any]:
        """POST /api/v1/exec/sop-requests: report a missing or improvement SOP draft request."""
        body = {
            "issue_id": issue_id,
            "title": title,
            "reason": reason,
            "requester_id": requester_id,
        }
        return self._dispatch("POST", "/api/v1/exec/sop-requests", tenant_id=tenant_id, body=body)

    def get_sop_status(self, sop_id: str, tenant_id: Optional[str] = None) -> Dict[str, Any]:
        """Fetch real-time publication status of an SOP (used for Rule 5 pre-mutation checks)."""
        return self._dispatch("GET", f"/api/v1/sops/{sop_id}/status", tenant_id=tenant_id)

    def verify_sop_status(self, sop_id: str, expected_hash: str, tenant_id: Optional[str] = None) -> Dict[str, Any]:
        """Perform authoritative pre-step status verification against Hub."""
        info = self.get_sop_status(sop_id, tenant_id=tenant_id)
        current_status = info.get("status")
        current_hash = info.get("canonical_hash")

        is_valid = (current_status == "PUBLISHED") and (current_hash == expected_hash)
        return {
            "sop_id": sop_id,
            "status": current_status,
            "canonical_hash": current_hash,
            "verified": is_valid,
        }

    def list_published_sops(self, tenant_id: str) -> List[SOPReference]:
        """List all published SOPs visible to the requesting tenant."""
        data = self._dispatch("GET", "/api/v1/sops", tenant_id=tenant_id)
        raw_items = data.get("sops", [])
        return [SOPReference.model_validate(item) for item in raw_items]
