"""Test-Lab Configuration for Real Adapters (B3).

Real adapters are off unless ELONE_ADAPTER_MODE=test_lab. Every endpoint,
host allowlist and secret path comes from the environment; nothing is
hardcoded. Missing settings fail closed with a list of what is missing.

Environment variables
---------------------
ELONE_ADAPTER_MODE            mock (default) | test_lab
VAULT_ADDR                    https://... Vault address
VAULT_ROLE_ID                 AppRole role ID
VAULT_SECRET_ID / _FILE       AppRole secret ID, or a file containing it
VAULT_NAMESPACE, VAULT_CACERT optional
WINRM_JEA_ALLOWED_HOSTS       comma-separated test-lab hosts the adapter may touch
WINRM_JEA_CONFIGURATION_NAME  JEA session configuration name registered on the hosts
WINRM_JEA_CREDENTIAL_PATH     Vault path of the JEA service account secret
WINRM_JEA_GRANTED_SCOPES      comma-separated scopes the JEA role allows
WINRM_JEA_PORT (5986), WINRM_JEA_AUTH (negotiate|kerberos), WINRM_JEA_CACERT optional
SERVICENOW_INSTANCE_URL       https://<dev-instance>.service-now.com
SERVICENOW_CREDENTIAL_PATH    Vault path of the integration user or OAuth token
SERVICENOW_CREDENTIAL_KIND    PASSWORD (default) | TOKEN
SERVICENOW_GRANTED_SCOPES     comma-separated scopes the integration user holds
SERVICENOW_CACERT             optional
"""

import os
import re
from typing import List, Literal, Mapping, Optional

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from contracts.adapters import HOSTNAME_PATTERN
from tools.credentials.broker import CredentialKindEnum

ADAPTER_MODE_VAR = "ELONE_ADAPTER_MODE"
TEST_LAB_MODE = "test_lab"


class TestLabConfigError(ValueError):
    """Raised when real adapters are disabled or their configuration is incomplete."""

    __test__ = False  # Not a pytest test class


def require_test_lab_mode(env: Mapping[str, str]) -> None:
    mode = (env.get(ADAPTER_MODE_VAR) or "mock").strip().lower()
    if mode != TEST_LAB_MODE:
        raise TestLabConfigError(
            f"REAL_ADAPTERS_DISABLED: {ADAPTER_MODE_VAR} is '{mode}'. Real adapters run only in the test lab "
            f"({ADAPTER_MODE_VAR}={TEST_LAB_MODE})."
        )


def _require(env: Mapping[str, str], names: List[str]) -> None:
    missing = [n for n in names if not (env.get(n) or "").strip()]
    if missing:
        raise TestLabConfigError(f"MISSING_SETTINGS: {', '.join(missing)}")


def _csv(env: Mapping[str, str], name: str) -> List[str]:
    return [item.strip() for item in (env.get(name) or "").split(",") if item.strip()]


def _https(url: str) -> str:
    if not url.lower().startswith("https://"):
        raise ValueError("must use https://")
    return url.rstrip("/")


class VaultConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    address: str
    role_id: str = Field(..., min_length=1)
    secret_id: SecretStr
    namespace: Optional[str] = None
    ca_cert: Optional[str] = None

    _check_address = field_validator("address")(classmethod(lambda cls, v: _https(v)))

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "VaultConfig":
        _require(env, ["VAULT_ADDR", "VAULT_ROLE_ID"])
        secret_id = (env.get("VAULT_SECRET_ID") or "").strip()
        secret_file = (env.get("VAULT_SECRET_ID_FILE") or "").strip()
        if not secret_id and secret_file:
            with open(secret_file, encoding="utf-8") as handle:
                secret_id = handle.read().strip()
        if not secret_id:
            raise TestLabConfigError("MISSING_SETTINGS: VAULT_SECRET_ID or VAULT_SECRET_ID_FILE")
        return cls(
            address=env["VAULT_ADDR"],
            role_id=env["VAULT_ROLE_ID"],
            secret_id=SecretStr(secret_id),
            namespace=env.get("VAULT_NAMESPACE") or None,
            ca_cert=env.get("VAULT_CACERT") or None,
        )


class WinRMJEAConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    allowed_hosts: List[str] = Field(..., min_length=1)
    configuration_name: str = Field(..., pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    credential_path: str
    granted_scopes: List[str] = Field(default_factory=list)
    port: int = Field(default=5986, ge=1, le=65535)
    auth: Literal["negotiate", "kerberos"] = "negotiate"
    ca_cert: Optional[str] = None

    @field_validator("allowed_hosts")
    @classmethod
    def _hosts_are_valid(cls, hosts: List[str]) -> List[str]:
        for host in hosts:
            if not re.match(HOSTNAME_PATTERN, host) or len(host) > 253:
                raise ValueError(f"'{host}' is not a valid hostname")
        return [h.lower() for h in hosts]

    def is_allowed(self, host: str) -> bool:
        return host.lower() in self.allowed_hosts

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "WinRMJEAConfig":
        require_test_lab_mode(env)
        _require(env, ["WINRM_JEA_ALLOWED_HOSTS", "WINRM_JEA_CONFIGURATION_NAME", "WINRM_JEA_CREDENTIAL_PATH"])
        return cls(
            allowed_hosts=_csv(env, "WINRM_JEA_ALLOWED_HOSTS"),
            configuration_name=env["WINRM_JEA_CONFIGURATION_NAME"],
            credential_path=env["WINRM_JEA_CREDENTIAL_PATH"],
            granted_scopes=_csv(env, "WINRM_JEA_GRANTED_SCOPES"),
            port=int(env.get("WINRM_JEA_PORT") or 5986),
            auth=(env.get("WINRM_JEA_AUTH") or "negotiate").lower(),
            ca_cert=env.get("WINRM_JEA_CACERT") or None,
        )


class ServiceNowConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    instance_url: str
    credential_path: str
    credential_kind: CredentialKindEnum = CredentialKindEnum.PASSWORD
    granted_scopes: List[str] = Field(default_factory=list)
    ca_cert: Optional[str] = None

    _check_url = field_validator("instance_url")(classmethod(lambda cls, v: _https(v)))

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "ServiceNowConfig":
        require_test_lab_mode(env)
        _require(env, ["SERVICENOW_INSTANCE_URL", "SERVICENOW_CREDENTIAL_PATH"])
        return cls(
            instance_url=env["SERVICENOW_INSTANCE_URL"],
            credential_path=env["SERVICENOW_CREDENTIAL_PATH"],
            credential_kind=(env.get("SERVICENOW_CREDENTIAL_KIND") or "PASSWORD").upper(),
            granted_scopes=_csv(env, "SERVICENOW_GRANTED_SCOPES"),
            ca_cert=env.get("SERVICENOW_CACERT") or None,
        )
