"""The one place the engine gets its Governance Hub: used by the console and the API.

ELONE_HUB_MODE picks the Hub:
- mock: the in-process MockHubService. Dev only (refused in uat/prod).
- real: HubClient over HTTP(S) to ELONE_HUB_URL with the agent service token, wrapped so
  every SOP must have an approved binding file (bindings/) before it can be planned.

Real mode needs ELONE_HUB_URL, the token, ELONE_HUB_PUBLIC_KEY, ELONE_HUB_KEY_ID and
ELONE_TENANT_ID. HTTPS is required, except http://127.0.0.1 or http://localhost in dev.
In uat/prod the token comes from the vault (ELONE_HUB_TOKEN_VAULT_PATH), never from the env,
and certificates are always verified (ELONE_HUB_CA_BUNDLE optional; mTLS optional via
ELONE_HUB_CLIENT_CERT and ELONE_HUB_CLIENT_KEY).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from agents.a2_planning.binding_files import ApprovedBindingSet
from agents.a2_planning.bindings import BindingRegistry
from contracts.sop import SignedSOPPayload, SOPReference
from hub_client.client import HubAuthorizationError, HubClient, TransportCallable
from hub_client.hub_plan_adapter import to_plannable_sop
from hub_client.token_manager import OAuth2TokenManager, TokenManagerError
from shared.environment import DevOnlyFeatureError, EnvironmentConfigError, current_env, is_dev, require_dev
from tools.credentials.vault import SecretSource, SecretSourceError, validate_secret_path
from tools.registry.registry import ToolRegistry

logger = logging.getLogger(__name__)

_LOCAL_HTTP_HOSTS = {"127.0.0.1", "localhost"}
DEFAULT_HUB_TIMEOUT_SECONDS = 10.0
MAX_HUB_TIMEOUT_SECONDS = 60.0
HUB_TOKEN_VAULT_KEY = "token"


class HubConfigError(RuntimeError):
    """The Hub configuration is missing or unsafe; the engine refuses to start or plan."""


class HubMode(str, Enum):
    MOCK = "mock"
    REAL = "real"


class HubSettings(BaseModel):
    """Validated Hub connection settings. The token never appears in repr or logs."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: HubMode
    url: Optional[str] = None
    tenant_id: Optional[str] = None
    public_key: Optional[str] = None
    key_id: Optional[str] = None
    token: Optional[SecretStr] = None
    token_vault_path: Optional[str] = None
    ca_bundle: Optional[str] = None
    client_cert: Optional[str] = None
    client_key: Optional[str] = None
    timeout_seconds: float = Field(default=DEFAULT_HUB_TIMEOUT_SECONDS, gt=0, le=MAX_HUB_TIMEOUT_SECONDS)


def _env(env: Mapping[str, str], name: str) -> Optional[str]:
    value = (env.get(name) or "").strip()
    return value or None


def _parse_mode(env: Mapping[str, str]) -> HubMode:
    raw = _env(env, "ELONE_HUB_MODE")
    if raw is None:
        # Default mock in dev; anywhere else the mock is refused, so default to real.
        return HubMode.MOCK if is_dev() else HubMode.REAL
    try:
        return HubMode(raw.lower())
    except ValueError as exc:
        raise HubConfigError(f"ELONE_HUB_MODE must be 'mock' or 'real', got {raw!r}") from exc


def _parse_timeout(env: Mapping[str, str]) -> float:
    raw = _env(env, "ELONE_HUB_TIMEOUT_SECONDS")
    if raw is None:
        return DEFAULT_HUB_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError as exc:
        raise HubConfigError("ELONE_HUB_TIMEOUT_SECONDS must be a number") from exc
    if not 0 < value <= MAX_HUB_TIMEOUT_SECONDS:
        raise HubConfigError(f"ELONE_HUB_TIMEOUT_SECONDS must be in (0, {MAX_HUB_TIMEOUT_SECONDS:g}]")
    return value


def check_hub_url_or_raise(url: str) -> str:
    """HTTPS, or plain http to this machine only in dev. No credentials, query or fragment."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in {"http", "https"} or not host:
        raise HubConfigError("ELONE_HUB_URL must be an http(s) URL with a host")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise HubConfigError("ELONE_HUB_URL must not contain credentials, a query or a fragment")
    if parts.scheme == "http":
        if host not in _LOCAL_HTTP_HOSTS:
            raise HubConfigError("ELONE_HUB_URL must use https:// (plain http is allowed only to 127.0.0.1/localhost in dev)")
        if not is_dev():
            raise HubConfigError(f"ELONE_HUB_URL must use https:// in ELONE_ENV={current_env().value}")
    return url.rstrip("/")


def load_hub_settings(env: Mapping[str, str] = os.environ) -> HubSettings:
    """Read and validate the Hub settings. Fails closed with a message naming what is wrong.

    The vault token is not read here: only its path is checked (see resolve_hub_token).
    """
    mode = _parse_mode(env)
    if mode == HubMode.MOCK:
        require_dev("the mock Hub (ELONE_HUB_MODE=mock)")
        return HubSettings(mode=mode)

    missing = [name for name in ("ELONE_HUB_URL", "ELONE_HUB_PUBLIC_KEY", "ELONE_HUB_KEY_ID", "ELONE_TENANT_ID")
               if _env(env, name) is None]
    env_token = _env(env, "ELONE_HUB_TOKEN")
    vault_path = _env(env, "ELONE_HUB_TOKEN_VAULT_PATH")
    if is_dev():
        if env_token is None and vault_path is None:
            missing.append("ELONE_HUB_TOKEN")
    else:
        if env_token is not None:
            raise HubConfigError(
                f"ELONE_HUB_TOKEN must not be set in ELONE_ENV={current_env().value}: "
                "the Hub token comes from the vault (ELONE_HUB_TOKEN_VAULT_PATH)"
            )
        if vault_path is None:
            missing.append("ELONE_HUB_TOKEN_VAULT_PATH")
    if missing:
        raise HubConfigError(f"Real Hub mode is missing: {', '.join(missing)}")

    if vault_path is not None:
        try:
            validate_secret_path(vault_path)
        except SecretSourceError as exc:
            raise HubConfigError(f"ELONE_HUB_TOKEN_VAULT_PATH is invalid: {exc.code}") from exc

    client_cert, client_key = _env(env, "ELONE_HUB_CLIENT_CERT"), _env(env, "ELONE_HUB_CLIENT_KEY")
    if (client_cert is None) != (client_key is None):
        raise HubConfigError("Set both ELONE_HUB_CLIENT_CERT and ELONE_HUB_CLIENT_KEY for mTLS, or neither")

    return HubSettings(
        mode=mode,
        url=check_hub_url_or_raise(env["ELONE_HUB_URL"].strip()),
        tenant_id=_env(env, "ELONE_TENANT_ID"),
        public_key=_env(env, "ELONE_HUB_PUBLIC_KEY"),
        key_id=_env(env, "ELONE_HUB_KEY_ID"),
        token=SecretStr(env_token) if env_token and is_dev() else None,
        token_vault_path=vault_path,
        ca_bundle=_env(env, "ELONE_HUB_CA_BUNDLE"),
        client_cert=client_cert,
        client_key=client_key,
        timeout_seconds=_parse_timeout(env),
    )


def resolve_hub_token(settings: HubSettings, secret_source: Optional[SecretSource] = None) -> SecretStr:
    """The agent token: from the env in dev, else from the vault. Never logged."""
    if settings.token is not None:
        return settings.token
    if settings.token_vault_path is None:
        raise HubConfigError("No Hub token is configured")
    if secret_source is None:
        secret_source = _vault_source_from_env()
    try:
        record = secret_source.read(settings.token_vault_path)
    except SecretSourceError as exc:
        raise HubConfigError(f"Could not read the Hub token from the vault: {exc.code}") from exc
    token = record.data.get(HUB_TOKEN_VAULT_KEY)
    if token is None or not token.get_secret_value().strip():
        raise HubConfigError(f"The vault secret has no '{HUB_TOKEN_VAULT_KEY}' value")
    return token


def _vault_source_from_env() -> SecretSource:
    """The engine's HashiCorp Vault (VAULT_* settings), as used by the real tool adapters."""
    from tools.adapters.real.config import TestLabConfigError, VaultConfig
    from tools.credentials.vault import HashiCorpVaultSource

    try:
        cfg = VaultConfig.from_env()
        return HashiCorpVaultSource(
            address=cfg.address, role_id=cfg.role_id, secret_id=cfg.secret_id,
            namespace=cfg.namespace, ca_cert=cfg.ca_cert,
        )
    except (TestLabConfigError, SecretSourceError, ValueError, OSError) as exc:
        raise HubConfigError(f"The vault is not configured for the Hub token: {type(exc).__name__}") from exc


class StaticHubTokenManager(OAuth2TokenManager):
    """Serves one fixed agent service token through the OAuth2TokenManager interface.

    The Hub has no OAuth2 endpoint: its agent tokens are issued by the Hub CLI with a TTL.
    There is no refresh flow; when the token expires the Hub answers 401 and the engine
    fails closed until an operator installs a new token.
    """

    def __init__(self, token: SecretStr):
        super().__init__(token_provider=self._refuse_refresh)
        if not token.get_secret_value().strip():
            raise TokenManagerError("The Hub token is empty")
        self._static_token = token

    @staticmethod
    def _refuse_refresh() -> Dict[str, Any]:
        raise TokenManagerError("The static Hub token has no refresh flow")

    def get_token(self, force_refresh: bool = False) -> str:
        return self._static_token.get_secret_value()

    def is_token_expiring(self, lead_time_seconds: Optional[int] = None) -> bool:
        return False

    def is_token_expired(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "StaticHubTokenManager(token=**********)"


class BoundHubClient:
    """HubClient for one tenant that only hands the planner SOPs with approved bindings.

    get_sop_by_id fetches and verifies the signed SOP (HubClient), checks the binding rules,
    registers the approved bindings and returns the planner-format payload. Requests for any
    other tenant are refused.
    """

    def __init__(
        self,
        hub_client: HubClient,
        tenant_id: str,
        bindings: ApprovedBindingSet,
        binding_registry: BindingRegistry,
        tool_registry: ToolRegistry,
    ):
        self._hub = hub_client
        self.tenant_id = tenant_id
        self._bindings = bindings
        self._binding_registry = binding_registry
        self._tool_registry = tool_registry

    def _tenant_or_raise(self, tenant_id: Optional[str]) -> str:
        if tenant_id is not None and tenant_id != self.tenant_id:
            raise HubAuthorizationError(
                f"This engine is connected to the Hub for tenant '{self.tenant_id}', not '{tenant_id}'"
            )
        return self.tenant_id

    def list_published_sops(self, tenant_id: str) -> List[SOPReference]:
        return self._hub.list_published_sops(self._tenant_or_raise(tenant_id))

    def get_sop_by_id(self, sop_id: str, tenant_id: str, requester_clearance: Optional[int] = None) -> SignedSOPPayload:
        tenant = self._tenant_or_raise(tenant_id)
        signed = self._hub.get_sop_by_id(sop_id, tenant, requester_clearance=requester_clearance)
        binding_file = self._bindings.approve_plan_bindings(signed, self._binding_registry, self._tool_registry)
        return to_plannable_sop(signed, binding_file)

    def get_sop_status(self, sop_id: str, tenant_id: Optional[str] = None) -> Dict[str, Any]:
        return self._hub.get_sop_status(sop_id, tenant_id=self._tenant_or_raise(tenant_id))

    def verify_sop_status(self, sop_id: str, expected_hash: str, tenant_id: Optional[str] = None) -> Dict[str, Any]:
        return self._hub.verify_sop_status(sop_id, expected_hash, tenant_id=self._tenant_or_raise(tenant_id))

    def create_sop_request(self, tenant_id: str, issue_id: str, title: str, reason: str, requester_id: str) -> Dict[str, Any]:
        return self._hub.create_sop_request(self._tenant_or_raise(tenant_id), issue_id, title, reason, requester_id)


@dataclass(frozen=True)
class EngineHub:
    """What the runtime needs: mock mode gives hub_service, real mode gives hub_client."""

    mode: HubMode
    settings: HubSettings
    hub_service: Optional[Any] = None
    hub_client: Optional[BoundHubClient] = None


def build_engine_hub(
    settings: HubSettings,
    *,
    tool_registry: ToolRegistry,
    binding_registry: BindingRegistry,
    bindings_dir: Optional[str] = None,
    secret_source: Optional[SecretSource] = None,
    transport: Optional[TransportCallable] = None,
    mock_factory: Optional[Callable[[], Any]] = None,
) -> EngineHub:
    """Build the engine's Hub from validated settings. The only Hub constructor for console and API."""
    if settings.mode == HubMode.MOCK:
        require_dev("the mock Hub (ELONE_HUB_MODE=mock)")
        if mock_factory is None:
            from hub_client.mock_hub import MockHubService
            mock_factory = MockHubService
        return EngineHub(mode=settings.mode, settings=settings, hub_service=mock_factory())

    if not (settings.url and settings.tenant_id and settings.public_key and settings.key_id):
        raise HubConfigError("Real Hub settings are incomplete; use load_hub_settings()")
    check_hub_url_or_raise(settings.url)
    token_manager = StaticHubTokenManager(resolve_hub_token(settings, secret_source))
    client_cert: Optional[Tuple[str, str]] = (
        (settings.client_cert, settings.client_key) if settings.client_cert and settings.client_key else None
    )
    client = HubClient(
        base_url=settings.url,
        token_manager=token_manager,
        client_cert=client_cert,
        ca_cert=settings.ca_bundle,
        hub_public_key=settings.public_key,
        hub_key_id=settings.key_id,
        transport=transport,
        timeout=settings.timeout_seconds,
    )
    bindings = ApprovedBindingSet.load_directory(bindings_dir or default_bindings_dir())
    logger.info("Real Hub mode: tenant=%s url=%s", settings.tenant_id, settings.url)
    return EngineHub(
        mode=settings.mode,
        settings=settings,
        hub_client=BoundHubClient(client, settings.tenant_id, bindings, binding_registry, tool_registry),
    )


def default_bindings_dir() -> str:
    """bindings/ at the repository root, unless ELONE_BINDINGS_DIR says otherwise."""
    configured = (os.environ.get("ELONE_BINDINGS_DIR") or "").strip()
    if configured:
        return configured
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bindings")


def hub_startup_problems(env: Mapping[str, str] = os.environ) -> List[str]:
    """Problems with the Hub settings, for the startup safety check (empty when safe)."""
    try:
        load_hub_settings(env)
    except (HubConfigError, DevOnlyFeatureError, EnvironmentConfigError) as exc:
        logger.error("Hub configuration refused: %s", exc)
        return [f"Hub configuration: {exc}"]
    return []
