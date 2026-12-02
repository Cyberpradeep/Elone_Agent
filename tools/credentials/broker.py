"""Per-Step Short-Lived Credentials (B3).

The executor asks the broker for a credential immediately before a step and
revokes it immediately after. Each StepCredential is bound to exactly one
issue, step, tool and operation, expires within max_ttl_seconds (default
5 minutes) and is refused once revoked. Adapters never see stored passwords
or long-lived keys directly.
"""

import contextlib
import logging
import threading
import uuid
from datetime import datetime, timedelta
from enum import Enum
from typing import Callable, Dict, Iterable, Iterator, Optional

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, SecretStr

from contracts.execution import ISSUE_ID_PATTERN
from contracts.tools import NAME_PATTERN
from tools.credentials.vault import SecretSource, SecretSourceError, validate_secret_path

logger = logging.getLogger(__name__)

MAX_CREDENTIAL_TTL_SECONDS = 900  # Never longer than the 15-minute Hub token


class CredentialError(Exception):
    """Raised when a credential cannot be issued or is not valid for a call."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class CredentialKindEnum(str, Enum):
    PASSWORD = "PASSWORD"  # username + password (WinRM JEA service account, ServiceNow basic auth)
    TOKEN = "TOKEN"  # bearer token only (ServiceNow OAuth)


class CredentialBinding(BaseModel):
    """Which secret path serves which tool, and which keys hold the username and secret."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_name: str = Field(..., pattern=NAME_PATTERN)
    path: str
    kind: CredentialKindEnum
    username_key: str = "username"
    secret_key: str = "password"


class StepCredential(BaseModel):
    """A credential valid for one step of one issue, for a few minutes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    credential_id: str = Field(..., pattern=r"^CRD-[a-f0-9]{12}$")
    tool_name: str = Field(..., pattern=NAME_PATTERN)
    operation: str = Field(..., pattern=NAME_PATTERN)
    issue_id: str = Field(..., pattern=ISSUE_ID_PATTERN)
    step_number: int = Field(..., ge=1)
    kind: CredentialKindEnum
    username: Optional[str] = None
    secret: SecretStr
    issued_at: datetime
    expires_at: datetime
    lease_id: Optional[str] = None
    _revoked: bool = PrivateAttr(default=False)

    @property
    def revoked(self) -> bool:
        return self._revoked

    def mark_revoked(self) -> None:
        self._revoked = True

    def check_for(self, tool_name: str, operation: str, now: Optional[datetime] = None) -> None:
        """Raise CredentialError unless this credential may be used for tool.operation right now."""
        now = now or datetime.utcnow()
        if self._revoked:
            raise CredentialError("CREDENTIAL_REVOKED", f"{self.credential_id} was revoked")
        if now >= self.expires_at:
            raise CredentialError("CREDENTIAL_EXPIRED", f"{self.credential_id} expired at {self.expires_at.isoformat()}")
        if (self.tool_name, self.operation) != (tool_name, operation):
            raise CredentialError(
                "CREDENTIAL_SCOPE_MISMATCH",
                f"{self.credential_id} was issued for {self.tool_name}.{self.operation}, not {tool_name}.{operation}",
            )

    def audit_view(self) -> Dict[str, object]:
        """Safe fields for the audit trail. Never includes the secret or lease ID."""
        return {
            "credential_id": self.credential_id,
            "tool_name": self.tool_name,
            "operation": self.operation,
            "issue_id": self.issue_id,
            "step_number": self.step_number,
            "kind": self.kind.value,
            "username": self.username,
            "issued_at": self.issued_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
        }


class CredentialBroker:
    """Issues and revokes per-step credentials from a SecretSource."""

    def __init__(
        self,
        source: SecretSource,
        bindings: Iterable[CredentialBinding],
        max_ttl_seconds: int = 300,
        clock: Callable[[], datetime] = datetime.utcnow,
    ):
        if not 1 <= max_ttl_seconds <= MAX_CREDENTIAL_TTL_SECONDS:
            raise ValueError(f"max_ttl_seconds must be between 1 and {MAX_CREDENTIAL_TTL_SECONDS}")
        self._source = source
        self._bindings: Dict[str, CredentialBinding] = {}
        for binding in bindings:
            validate_secret_path(binding.path)
            self._bindings[binding.tool_name] = binding
        self._max_ttl = max_ttl_seconds
        self._clock = clock
        self._active: Dict[str, StepCredential] = {}
        self._lock = threading.Lock()

    @property
    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    def has_binding(self, tool_name: str) -> bool:
        return tool_name in self._bindings

    def issue(self, tool_name: str, operation: str, issue_id: str, step_number: int) -> StepCredential:
        binding = self._bindings.get(tool_name)
        if binding is None:
            raise CredentialError("NO_CREDENTIAL_BINDING", f"No secret path is configured for '{tool_name}'")

        try:
            record = self._source.read(binding.path)
        except SecretSourceError as e:
            raise CredentialError(e.code, e.message) from e

        secret = record.data.get(binding.secret_key)
        username = record.data.get(binding.username_key)
        if secret is None:
            raise CredentialError("SECRET_INCOMPLETE", f"Secret for '{tool_name}' has no '{binding.secret_key}' key")
        if binding.kind == CredentialKindEnum.PASSWORD and username is None:
            raise CredentialError("SECRET_INCOMPLETE", f"Secret for '{tool_name}' has no '{binding.username_key}' key")

        ttl = min(self._max_ttl, record.lease_seconds or self._max_ttl)
        now = self._clock()
        credential = StepCredential(
            credential_id=f"CRD-{uuid.uuid4().hex[:12]}",
            tool_name=tool_name,
            operation=operation,
            issue_id=issue_id,
            step_number=step_number,
            kind=binding.kind,
            username=username.get_secret_value() if username is not None else None,
            secret=secret,
            issued_at=now,
            expires_at=now + timedelta(seconds=ttl),
            lease_id=record.lease_id,
        )
        with self._lock:
            self._active[credential.credential_id] = credential
        logger.info("Issued %s for %s.%s (%s step %s, ttl %ss)", credential.credential_id, tool_name, operation,
                    issue_id, step_number, ttl)
        return credential

    def revoke(self, credential: StepCredential) -> None:
        """Revoke a credential. Safe to call twice. Lease revocation failures are logged, not hidden."""
        credential.mark_revoked()
        with self._lock:
            self._active.pop(credential.credential_id, None)
        if credential.lease_id:
            try:
                self._source.revoke_lease(credential.lease_id)
            except SecretSourceError:
                logger.error("Lease revocation failed for %s; it will expire on its own TTL", credential.credential_id)

    def revoke_all(self) -> int:
        """Revoke every active credential (kill switch). Returns how many were revoked."""
        with self._lock:
            active = list(self._active.values())
        for credential in active:
            self.revoke(credential)
        return len(active)

    @contextlib.contextmanager
    def step_credential(self, tool_name: str, operation: str, issue_id: str, step_number: int) -> Iterator[StepCredential]:
        """Issue a credential for one step and always revoke it afterwards."""
        credential = self.issue(tool_name, operation, issue_id, step_number)
        try:
            yield credential
        finally:
            self.revoke(credential)
