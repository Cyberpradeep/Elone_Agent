"""Real adapters for the test lab (B3): WinRM JEA and ServiceNow.

Use build_test_lab_registry() to get a registry with the real adapters
installed and a CredentialBroker backed by HashiCorp Vault. It refuses to
build unless ELONE_ADAPTER_MODE=test_lab.
"""

import os
from typing import Mapping, Optional, Tuple

from tools.adapters.real.config import (
    ServiceNowConfig,
    TestLabConfigError,
    VaultConfig,
    WinRMJEAConfig,
    require_test_lab_mode,
)
from tools.adapters.real.servicenow import ServiceNowAdapter
from tools.adapters.real.shell_exec import RealShellExec
from tools.adapters.real.winrm_jea import PSCommand, PSResult, PowerShellRunner, PypsrpRunner, WinRMJEAAdapter
from tools.credentials.broker import CredentialBinding, CredentialBroker, CredentialKindEnum
from tools.credentials.vault import HashiCorpVaultSource, SecretSource
from tools.registry.registry import ToolRegistry


def build_test_lab_registry(
    env: Mapping[str, str] = os.environ,
    registry: Optional[ToolRegistry] = None,
    secret_source: Optional[SecretSource] = None,
) -> Tuple[ToolRegistry, CredentialBroker]:
    """Install the real WinRM JEA and ServiceNow adapters and build their credential broker."""
    require_test_lab_mode(env)
    winrm_cfg = WinRMJEAConfig.from_env(env)
    snow_cfg = ServiceNowConfig.from_env(env)

    if secret_source is None:
        vault_cfg = VaultConfig.from_env(env)
        secret_source = HashiCorpVaultSource(
            address=vault_cfg.address,
            role_id=vault_cfg.role_id,
            secret_id=vault_cfg.secret_id,
            namespace=vault_cfg.namespace,
            ca_cert=vault_cfg.ca_cert,
        )

    secret_key = "token" if snow_cfg.credential_kind == CredentialKindEnum.TOKEN else "password"
    broker = CredentialBroker(
        secret_source,
        [
            CredentialBinding(tool_name="winrm_jea", path=winrm_cfg.credential_path, kind=CredentialKindEnum.PASSWORD),
            CredentialBinding(
                tool_name="servicenow",
                path=snow_cfg.credential_path,
                kind=snow_cfg.credential_kind,
                secret_key=secret_key,
            ),
        ],
    )

    registry = registry or ToolRegistry()
    registry.register_adapter(WinRMJEAAdapter(winrm_cfg), granted_scopes=winrm_cfg.granted_scopes)
    registry.register_adapter(ServiceNowAdapter(snow_cfg), granted_scopes=snow_cfg.granted_scopes)
    return registry, broker


__all__ = [
    "PSCommand",
    "PSResult",
    "PowerShellRunner",
    "PypsrpRunner",
    "RealShellExec",
    "ServiceNowAdapter",
    "ServiceNowConfig",
    "TestLabConfigError",
    "VaultConfig",
    "WinRMJEAAdapter",
    "WinRMJEAConfig",
    "build_test_lab_registry",
    "require_test_lab_mode",
]
