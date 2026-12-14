"""Step 4b: the one Hub factory (ELONE_HUB_MODE), the static token, the pre-step guard and API startup."""

import os

import pytest
from pydantic import SecretStr

from agents.a2_planning.bindings import BindingRegistry
from hub_client.factory import (
    BoundHubClient,
    HubConfigError,
    HubMode,
    HubSettings,
    StaticHubTokenManager,
    build_engine_hub,
    check_hub_url_or_raise,
    default_bindings_dir,
    hub_startup_problems,
    load_hub_settings,
    resolve_hub_token,
)
from hub_client.token_manager import TokenManagerError
from orchestrator.pre_step_guard import verify_pre_step_guard
from shared.environment import DevOnlyFeatureError, UnsafeStartupError
from tools.adapters.mock import build_mock_registry
from tools.credentials.vault import InMemorySecretSource

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TOKEN = "agent-token-for-tests-only"
HUB_VARS = ["ELONE_HUB_MODE", "ELONE_HUB_URL", "ELONE_HUB_TOKEN", "ELONE_HUB_TOKEN_VAULT_PATH", "ELONE_TENANT_ID",
            "ELONE_HUB_PUBLIC_KEY", "ELONE_HUB_KEY_ID", "ELONE_HUB_CA_BUNDLE", "ELONE_HUB_CLIENT_CERT",
            "ELONE_HUB_CLIENT_KEY", "ELONE_HUB_TIMEOUT_SECONDS", "ELONE_BINDINGS_DIR"]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in HUB_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ELONE_ENV", "dev")


def _real_env(**over) -> dict:
    env = {"ELONE_HUB_MODE": "real", "ELONE_HUB_URL": "http://127.0.0.1:8000", "ELONE_HUB_TOKEN": TOKEN,
           "ELONE_TENANT_ID": "tn_northwind", "ELONE_HUB_PUBLIC_KEY": "ab" * 32, "ELONE_HUB_KEY_ID": "test-key-1"}
    env.update(over)
    return {k: v for k, v in env.items() if v is not None}


# --- mode -----------------------------------------------------------------------------


def test_default_mode_is_mock_in_dev():
    assert load_hub_settings({}).mode == HubMode.MOCK


@pytest.mark.parametrize("env", ["uat", "prod"])
def test_mock_mode_refused_outside_dev(monkeypatch, env):
    monkeypatch.setenv("ELONE_ENV", env)
    with pytest.raises(DevOnlyFeatureError):
        load_hub_settings({"ELONE_HUB_MODE": "mock"})


@pytest.mark.parametrize("env", ["uat", "prod"])
def test_default_mode_outside_dev_is_real_and_needs_settings(monkeypatch, env):
    monkeypatch.setenv("ELONE_ENV", env)
    with pytest.raises(HubConfigError, match="missing: ELONE_HUB_URL"):
        load_hub_settings({})


def test_unknown_mode_refused():
    with pytest.raises(HubConfigError, match="'mock' or 'real'"):
        load_hub_settings({"ELONE_HUB_MODE": "fake"})


# --- real mode: required settings ---------------------------------------------------------


@pytest.mark.parametrize("missing", ["ELONE_HUB_URL", "ELONE_HUB_TOKEN", "ELONE_HUB_PUBLIC_KEY",
                                     "ELONE_HUB_KEY_ID", "ELONE_TENANT_ID"])
def test_real_mode_refuses_when_a_setting_is_missing(missing):
    with pytest.raises(HubConfigError, match=f"missing: .*{missing}"):
        load_hub_settings(_real_env(**{missing: None}))


def test_real_mode_dev_settings_are_loaded_and_token_is_hidden():
    settings = load_hub_settings(_real_env(ELONE_HUB_TIMEOUT_SECONDS="5"))
    assert settings.mode == HubMode.REAL and settings.url == "http://127.0.0.1:8000"
    assert settings.timeout_seconds == 5.0
    assert TOKEN not in repr(settings) and TOKEN not in str(settings.model_dump())


@pytest.mark.parametrize("value", ["abc", "0", "61"])
def test_bad_timeout_refused(value):
    with pytest.raises(HubConfigError, match="ELONE_HUB_TIMEOUT_SECONDS"):
        load_hub_settings(_real_env(ELONE_HUB_TIMEOUT_SECONDS=value))


def test_mtls_needs_both_cert_and_key():
    with pytest.raises(HubConfigError, match="both"):
        load_hub_settings(_real_env(ELONE_HUB_URL="https://hub.example.test", ELONE_HUB_CLIENT_CERT="c.pem"))
    s = load_hub_settings(_real_env(ELONE_HUB_URL="https://hub.example.test", ELONE_HUB_CLIENT_CERT="c.pem",
                                    ELONE_HUB_CLIENT_KEY="k.pem", ELONE_HUB_CA_BUNDLE="ca.pem"))
    assert (s.client_cert, s.client_key, s.ca_bundle) == ("c.pem", "k.pem", "ca.pem")


# --- real mode: https rules --------------------------------------------------------------


@pytest.mark.parametrize("url", ["http://127.0.0.1:8000", "http://localhost:8000/", "https://hub.example.test"])
def test_localhost_http_and_https_allowed_in_dev(url):
    assert load_hub_settings(_real_env(ELONE_HUB_URL=url)).url == url.rstrip("/")


@pytest.mark.parametrize("url", ["http://hub.example.test", "http://10.0.0.5:8000", "ftp://hub.example.test",
                                 "https://user:pw@hub.example.test", "https://hub.example.test/?x=1", "https://"])
def test_insecure_or_malformed_urls_refused(url):
    with pytest.raises(HubConfigError):
        check_hub_url_or_raise(url)


@pytest.mark.parametrize("env", ["uat", "prod"])
@pytest.mark.parametrize("url", ["http://127.0.0.1:8000", "http://localhost:8000"])
def test_localhost_http_refused_outside_dev(monkeypatch, env, url):
    monkeypatch.setenv("ELONE_ENV", env)
    with pytest.raises(HubConfigError, match="https"):
        load_hub_settings(_real_env(ELONE_HUB_URL=url, ELONE_HUB_TOKEN=None,
                                    ELONE_HUB_TOKEN_VAULT_PATH="secret/elone/hub-token"))


@pytest.mark.parametrize("env", ["uat", "prod"])
def test_uat_prod_take_the_token_from_the_vault_only(monkeypatch, env):
    monkeypatch.setenv("ELONE_ENV", env)
    with pytest.raises(HubConfigError, match="must not be set"):
        load_hub_settings(_real_env(ELONE_HUB_URL="https://hub.example.test"))
    with pytest.raises(HubConfigError, match="ELONE_HUB_TOKEN_VAULT_PATH"):
        load_hub_settings(_real_env(ELONE_HUB_URL="https://hub.example.test", ELONE_HUB_TOKEN=None))
    s = load_hub_settings(_real_env(ELONE_HUB_URL="https://hub.example.test", ELONE_HUB_TOKEN=None,
                                    ELONE_HUB_TOKEN_VAULT_PATH="secret/elone/hub-token"))
    assert s.token is None and s.token_vault_path == "secret/elone/hub-token"


def test_invalid_vault_path_refused():
    with pytest.raises(HubConfigError, match="VAULT_PATH is invalid"):
        load_hub_settings(_real_env(ELONE_HUB_TOKEN=None, ELONE_HUB_TOKEN_VAULT_PATH="../etc/passwd"))


# --- token -----------------------------------------------------------------------------


def test_token_from_vault_source():
    settings = HubSettings(mode=HubMode.REAL, token_vault_path="secret/elone/hub-token")
    source = InMemorySecretSource({"secret/elone/hub-token": {"token": TOKEN}})
    assert resolve_hub_token(settings, source).get_secret_value() == TOKEN


@pytest.mark.parametrize("secrets, match", [
    ({}, "Could not read"),
    ({"secret/elone/hub-token": {"password": "x"}}, "no 'token' value"),
    ({"secret/elone/hub-token": {"token": "  "}}, "no 'token' value"),
])
def test_vault_token_problems_fail_closed(secrets, match):
    settings = HubSettings(mode=HubMode.REAL, token_vault_path="secret/elone/hub-token")
    with pytest.raises(HubConfigError, match=match):
        resolve_hub_token(settings, InMemorySecretSource(secrets))


def test_no_token_configured_fails_closed():
    with pytest.raises(HubConfigError, match="No Hub token"):
        resolve_hub_token(HubSettings(mode=HubMode.REAL))


def test_vault_path_without_vault_settings_fails_closed(monkeypatch):
    for name in ("VAULT_ADDR", "VAULT_ROLE_ID", "VAULT_SECRET_ID", "VAULT_SECRET_ID_FILE"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(HubConfigError, match="vault is not configured"):
        resolve_hub_token(HubSettings(mode=HubMode.REAL, token_vault_path="secret/elone/hub-token"))


def test_static_token_manager_serves_token_without_refresh_and_hides_it(caplog):
    tm = StaticHubTokenManager(SecretStr(TOKEN))
    assert tm.get_token() == TOKEN and tm.get_token(force_refresh=True) == TOKEN
    assert tm.is_token_expiring() is False and tm.is_token_expired() is False
    assert TOKEN not in repr(tm)
    with pytest.raises(TokenManagerError, match="no refresh"):
        tm._refuse_refresh()
    with pytest.raises(TokenManagerError, match="empty"):
        StaticHubTokenManager(SecretStr("   "))


# --- the factory -------------------------------------------------------------------------


def test_factory_mock_mode_returns_the_mock_service_in_dev():
    hub = build_engine_hub(HubSettings(mode=HubMode.MOCK), tool_registry=build_mock_registry(hang_seconds=0.01)[0],
                           binding_registry=BindingRegistry(register_defaults=False), mock_factory=lambda: "mock-hub")
    assert hub.hub_service == "mock-hub" and hub.hub_client is None


def test_factory_mock_mode_default_builds_mockhubservice():
    from hub_client.mock_hub import MockHubService

    hub = build_engine_hub(HubSettings(mode=HubMode.MOCK), tool_registry=build_mock_registry(hang_seconds=0.01)[0],
                           binding_registry=BindingRegistry(register_defaults=False))
    assert isinstance(hub.hub_service, MockHubService)


def test_factory_mock_mode_refused_outside_dev(monkeypatch):
    monkeypatch.setenv("ELONE_ENV", "prod")
    with pytest.raises(DevOnlyFeatureError):
        build_engine_hub(HubSettings(mode=HubMode.MOCK), tool_registry=None, binding_registry=None)


def test_factory_real_mode_builds_bound_client_with_real_transport(caplog):
    settings = load_hub_settings(_real_env())
    hub = build_engine_hub(settings, tool_registry=build_mock_registry(hang_seconds=0.01)[0],
                           binding_registry=BindingRegistry(register_defaults=False),
                           bindings_dir=os.path.join(REPO_ROOT, "bindings"))
    assert isinstance(hub.hub_client, BoundHubClient) and hub.hub_service is None
    inner = hub.hub_client._hub
    assert inner.base_url == "http://127.0.0.1:8000" and inner.hub_key_id == "test-key-1"
    assert inner._transport.__name__ == "_transport"  # build_requests_mtls_transport, never a mock
    assert TOKEN not in caplog.text


def test_factory_real_mode_passes_mtls_paths():
    settings = load_hub_settings(_real_env(ELONE_HUB_URL="https://hub.example.test", ELONE_HUB_CLIENT_CERT="c.pem",
                                           ELONE_HUB_CLIENT_KEY="k.pem", ELONE_HUB_CA_BUNDLE="ca.pem"))
    hub = build_engine_hub(settings, tool_registry=build_mock_registry(hang_seconds=0.01)[0],
                           binding_registry=BindingRegistry(register_defaults=False),
                           bindings_dir=os.path.join(REPO_ROOT, "bindings"))
    inner = hub.hub_client._hub
    assert inner.client_cert == ("c.pem", "k.pem") and inner.ca_cert == "ca.pem"


def test_factory_real_mode_refuses_incomplete_settings():
    with pytest.raises(HubConfigError, match="incomplete"):
        build_engine_hub(HubSettings(mode=HubMode.REAL, url="https://hub.example.test"), tool_registry=None,
                         binding_registry=None)


def test_default_bindings_dir(monkeypatch):
    assert default_bindings_dir() == os.path.join(REPO_ROOT, "bindings")
    monkeypatch.setenv("ELONE_BINDINGS_DIR", "/srv/bindings")
    assert default_bindings_dir() == "/srv/bindings"


# --- startup checks: console and API use the same rules -------------------------------------


def test_hub_startup_problems():
    assert hub_startup_problems({}) == []
    assert "missing" in hub_startup_problems({"ELONE_HUB_MODE": "real"})[0]


def test_api_refuses_bad_hub_settings_even_in_dev(monkeypatch, tmp_path):
    import api

    monkeypatch.setattr(api, "_DEMO_TOKENS_FILE", str(tmp_path / "tokens.txt"))
    monkeypatch.setenv("ELONE_HUB_MODE", "real")
    with pytest.raises(UnsafeStartupError, match="Hub configuration"):
        api.create_api_app()
    for k, v in _real_env().items():
        monkeypatch.setenv(k, v)
    assert api.create_api_app() is not None


def test_console_refuses_bad_hub_settings_in_dev(monkeypatch):
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location("run_full_console_4b", os.path.join(REPO_ROOT, "scripts", "run_full_console.py"))
    console = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(console)
    monkeypatch.setattr(console, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setenv("ELONE_HUB_MODE", "real")
    monkeypatch.setattr(sys, "argv", ["run_full_console.py", "--no-seed"])
    with pytest.raises(UnsafeStartupError, match="Hub configuration"):
        console.main()


# --- pre-step guard ----------------------------------------------------------------------


def test_pre_step_guard_without_a_hub_fails_closed():
    res = verify_pre_step_guard("SOP-V1-ALPHA", "a" * 64, hub_service=None)
    assert res.passed is False and res.stopped is True
    assert "Hub status unavailable" in res.reason


def test_pre_step_guard_malformed_status_fails_closed():
    class _Hub:
        def get_sop_status(self, sop_id):
            return ["PUBLISHED"]

    res = verify_pre_step_guard("SOP-V1-ALPHA", "a" * 64, hub_service=_Hub())
    assert res.passed is False and "malformed" in res.reason


def test_pre_step_guard_hub_error_fails_closed():
    class _Hub:
        def get_sop_status(self, sop_id):
            raise ConnectionError("down")

    res = verify_pre_step_guard("SOP-V1-ALPHA", "a" * 64, hub_service=_Hub())
    assert res.passed is False and res.reason.startswith("Hub status unavailable")


def test_pre_step_guard_module_no_longer_imports_the_mock_hub():
    import orchestrator.pre_step_guard as guard

    assert not hasattr(guard, "MockHubService")
