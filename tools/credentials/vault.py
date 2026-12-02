"""Secret Sources: where credentials are read from (B3).

SecretSource is the interface. Two implementations:
- InMemorySecretSource: synthetic secrets for tests and local runs.
- HashiCorpVaultSource: HashiCorp Vault over HTTPS, logging in with AppRole
  (short-lived Vault token, renewed automatically). Reads KV v2 secrets and
  dynamic secrets (e.g. the Active Directory secrets engine), which come with
  a lease the engine revokes after the step.

Secret values are held as SecretStr so they never appear in logs or reprs.
"""

import logging
import re
import time
from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, List, Optional

import httpx
from pydantic import BaseModel, ConfigDict, SecretStr

logger = logging.getLogger(__name__)

SECRET_PATH_PATTERN = re.compile(r"^[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+){0,15}$")
TOKEN_RENEW_MARGIN_SECONDS = 30


class SecretSourceError(Exception):
    """Raised when a secret cannot be read. `code` is safe to log; the message never holds secrets."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class SecretRecord(BaseModel):
    """One secret read from a source, with its lease if the source issued one."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    data: Dict[str, SecretStr]
    lease_seconds: Optional[int] = None
    lease_id: Optional[str] = None


class SecretSource(ABC):
    @abstractmethod
    def read(self, path: str) -> SecretRecord:
        """Read the secret at path or raise SecretSourceError."""

    def revoke_lease(self, lease_id: str) -> None:
        """Revoke a dynamic secret lease. Sources without leases do nothing."""


def validate_secret_path(path: str) -> str:
    if not SECRET_PATH_PATTERN.match(path or ""):
        raise SecretSourceError("INVALID_SECRET_PATH", "Secret path must be slash-separated [A-Za-z0-9_-] segments")
    return path


class InMemorySecretSource(SecretSource):
    """Synthetic secrets for tests. Optionally issues leases so revocation can be asserted."""

    def __init__(self, secrets: Dict[str, Dict[str, str]], lease_seconds: Optional[int] = None):
        self._secrets = {path: dict(values) for path, values in secrets.items()}
        self.lease_seconds = lease_seconds
        self.revoked_leases: List[str] = []
        self.read_count = 0
        self.available = True

    def read(self, path: str) -> SecretRecord:
        validate_secret_path(path)
        if not self.available:
            raise SecretSourceError("VAULT_UNAVAILABLE", "Secret source is not reachable")
        values = self._secrets.get(path)
        if values is None:
            raise SecretSourceError("SECRET_NOT_FOUND", f"No secret at '{path}'")
        self.read_count += 1
        lease_id = f"lease/{path}/{self.read_count}" if self.lease_seconds else None
        return SecretRecord(
            data={k: SecretStr(v) for k, v in values.items()},
            lease_seconds=self.lease_seconds,
            lease_id=lease_id,
        )

    def revoke_lease(self, lease_id: str) -> None:
        self.revoked_leases.append(lease_id)


class HashiCorpVaultSource(SecretSource):
    """HashiCorp Vault over HTTPS with AppRole login."""

    def __init__(
        self,
        address: str,
        role_id: str,
        secret_id: SecretStr,
        namespace: Optional[str] = None,
        ca_cert: Optional[str] = None,
        timeout_seconds: float = 5.0,
        transport: Optional[httpx.BaseTransport] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        if not address.lower().startswith("https://"):
            raise SecretSourceError("INSECURE_VAULT_ADDRESS", "Vault address must use https://")
        self._role_id = role_id
        self._secret_id = secret_id
        self._clock = clock
        headers = {"X-Vault-Namespace": namespace} if namespace else {}
        self._http = httpx.Client(
            base_url=address.rstrip("/"),
            timeout=timeout_seconds,
            verify=ca_cert or True,
            transport=transport,
            headers=headers,
        )
        self._token: Optional[SecretStr] = None
        self._token_expires_at = 0.0

    # --- authentication ---

    def _login(self) -> None:
        body = self._send(
            "POST",
            "/v1/auth/approle/login",
            json={"role_id": self._role_id, "secret_id": self._secret_id.get_secret_value()},
            authenticated=False,
        )
        auth = body.get("auth") or {}
        token = auth.get("client_token")
        if not token:
            raise SecretSourceError("VAULT_LOGIN_FAILED", "AppRole login returned no client token")
        self._token = SecretStr(token)
        self._token_expires_at = self._clock() + max(int(auth.get("lease_duration") or 0), 0)
        logger.info("Vault AppRole login succeeded; token valid for %ss", auth.get("lease_duration"))

    def _ensure_token(self) -> SecretStr:
        if self._token is None or self._clock() >= self._token_expires_at - TOKEN_RENEW_MARGIN_SECONDS:
            self._login()
        return self._token  # type: ignore[return-value]

    # --- transport ---

    def _send(self, method: str, url: str, json: Optional[Dict[str, Any]] = None, authenticated: bool = True) -> Dict:
        headers = {"X-Vault-Token": self._ensure_token().get_secret_value()} if authenticated else {}
        try:
            response = self._http.request(method, url, json=json, headers=headers)
        except httpx.TransportError as e:
            raise SecretSourceError("VAULT_UNAVAILABLE", f"Cannot reach Vault ({type(e).__name__})") from e

        if response.status_code == 204:
            return {}
        if response.status_code == 403:
            if authenticated:
                self._token = None  # Token may have been revoked; next call logs in again
            raise SecretSourceError("VAULT_ACCESS_DENIED", f"Vault denied {method} {url}")
        if response.status_code == 404:
            raise SecretSourceError("SECRET_NOT_FOUND", f"Vault has nothing at {url}")
        if response.status_code >= 400:
            raise SecretSourceError("VAULT_ERROR", f"Vault returned HTTP {response.status_code} for {url}")
        try:
            return response.json()
        except ValueError as e:
            raise SecretSourceError("VAULT_ERROR", "Vault returned a non-JSON body") from e

    # --- SecretSource ---

    def read(self, path: str) -> SecretRecord:
        validate_secret_path(path)
        body = self._send("GET", f"/v1/{path}")
        data = body.get("data") or {}
        # KV v2 nests the secret under data.data alongside data.metadata
        if isinstance(data.get("data"), dict) and "metadata" in data:
            data = data["data"]
        values = {str(k): SecretStr(str(v)) for k, v in data.items() if v is not None}
        if not values:
            raise SecretSourceError("SECRET_NOT_FOUND", f"Vault secret '{path}' is empty")
        lease_seconds = int(body.get("lease_duration") or 0) or None
        return SecretRecord(data=values, lease_seconds=lease_seconds, lease_id=body.get("lease_id") or None)

    def revoke_lease(self, lease_id: str) -> None:
        self._send("PUT", "/v1/sys/leases/revoke", json={"lease_id": lease_id})

    def close(self) -> None:
        self._http.close()
