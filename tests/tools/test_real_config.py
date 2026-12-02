"""Tests for test-lab configuration and the real-adapter registry factory."""

import pytest

from tools.adapters.real import build_test_lab_registry
from tools.adapters.real.config import ServiceNowConfig, TestLabConfigError, VaultConfig, WinRMJEAConfig
from tools.adapters.real.servicenow import ServiceNowAdapter
from tools.adapters.real.winrm_jea import WinRMJEAAdapter
from tools.credentials import InMemorySecretSource
from tools.registry.registry import ToolAccessStatusEnum

ENV = {
    "ELONE_ADAPTER_MODE": "test_lab",
    "WINRM_JEA_ALLOWED_HOSTS": "PRN-SRV-01, WKS-0142",
    "WINRM_JEA_CONFIGURATION_NAME": "EloneExecEngine",
    "WINRM_JEA_CREDENTIAL_PATH": "kv/data/elone/winrm",
    "WINRM_JEA_GRANTED_SCOPES": "service.read,service.restart",
    "SERVICENOW_INSTANCE_URL": "https://dev00000.service-now.com",
    "SERVICENOW_CREDENTIAL_PATH": "kv/data/elone/snow",
    "SERVICENOW_GRANTED_SCOPES": "incident.read",
    "VAULT_ADDR": "https://vault.lab.test",
    "VAULT_ROLE_ID": "role-1",
    "VAULT_SECRET_ID": "secret-1",
}


@pytest.mark.parametrize("mode", [None, "mock", "production"])
def test_real_adapters_disabled_outside_test_lab(mode):
    env = {k: v for k, v in ENV.items() if k != "ELONE_ADAPTER_MODE"}
    if mode:
        env["ELONE_ADAPTER_MODE"] = mode
    for build in (WinRMJEAConfig.from_env, ServiceNowConfig.from_env, build_test_lab_registry):
        with pytest.raises(TestLabConfigError, match="REAL_ADAPTERS_DISABLED"):
            build(env)


def test_missing_settings_are_listed():
    env = {"ELONE_ADAPTER_MODE": "test_lab"}
    with pytest.raises(TestLabConfigError) as e:
        WinRMJEAConfig.from_env(env)
    assert "WINRM_JEA_ALLOWED_HOSTS" in str(e.value) and "WINRM_JEA_CREDENTIAL_PATH" in str(e.value)


def test_winrm_config_parses_and_lowercases_hosts():
    cfg = WinRMJEAConfig.from_env(ENV)
    assert cfg.allowed_hosts == ["prn-srv-01", "wks-0142"]
    assert cfg.port == 5986 and cfg.auth == "negotiate"
    assert cfg.is_allowed("PRN-SRV-01") and not cfg.is_allowed("DC-01")


@pytest.mark.parametrize("hosts", ["bad host", "host;rm", ""])
def test_winrm_config_rejects_bad_or_empty_allowlist(hosts):
    with pytest.raises((ValueError, TestLabConfigError)):
        WinRMJEAConfig.from_env({**ENV, "WINRM_JEA_ALLOWED_HOSTS": hosts})


def test_winrm_auth_must_be_negotiate_or_kerberos():
    with pytest.raises(ValueError):
        WinRMJEAConfig.from_env({**ENV, "WINRM_JEA_AUTH": "basic"})


def test_https_is_required():
    with pytest.raises(ValueError):
        ServiceNowConfig.from_env({**ENV, "SERVICENOW_INSTANCE_URL": "http://dev00000.service-now.com"})
    with pytest.raises(ValueError):
        VaultConfig.from_env({**ENV, "VAULT_ADDR": "http://vault"})


def test_vault_secret_id_from_file(tmp_path):
    secret_file = tmp_path / "secret_id"
    secret_file.write_text("from-file\n", encoding="utf-8")
    env = {k: v for k, v in ENV.items() if k != "VAULT_SECRET_ID"}
    cfg = VaultConfig.from_env({**env, "VAULT_SECRET_ID_FILE": str(secret_file)})
    assert cfg.secret_id.get_secret_value() == "from-file"
    assert "from-file" not in repr(cfg)


def test_vault_secret_id_required():
    env = {k: v for k, v in ENV.items() if k != "VAULT_SECRET_ID"}
    with pytest.raises(TestLabConfigError, match="VAULT_SECRET_ID"):
        VaultConfig.from_env(env)


def test_build_test_lab_registry_installs_real_adapters_and_broker():
    source = InMemorySecretSource({
        "kv/data/elone/winrm": {"username": "svc", "password": "p"},
        "kv/data/elone/snow": {"username": "int", "password": "p"},
    })
    registry, broker = build_test_lab_registry(ENV, secret_source=source)
    assert isinstance(registry.get_adapter("winrm_jea"), WinRMJEAAdapter)
    assert isinstance(registry.get_adapter("servicenow"), ServiceNowAdapter)
    assert broker.has_binding("winrm_jea") and broker.has_binding("servicenow")
    # Scopes come only from configuration: restart granted, DNS flush not
    assert registry.check_access("winrm_jea", "restart_service").allowed
    assert registry.check_access("winrm_jea", "flush_dns").status == ToolAccessStatusEnum.TOOL_NOT_AUTHORISED
    assert registry.check_access("servicenow", "add_work_note").status == ToolAccessStatusEnum.TOOL_NOT_AUTHORISED
    # Other tools are not installed by this factory
    assert registry.check_access("pagerduty", "trigger_page").status == ToolAccessStatusEnum.TOOL_MISSING
    assert broker.issue("winrm_jea", "get_service", "INC-2041", 1).username == "svc"
