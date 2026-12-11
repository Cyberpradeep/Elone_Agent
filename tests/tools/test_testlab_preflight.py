"""Unit tests for scripts/preflight_testlab.py (no network, no credentials)."""

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

READY_ENV = {
    "ELONE_TESTLAB_LIVE": "1",
    "ELONE_ADAPTER_MODE": "test_lab",
    "VAULT_ADDR": "https://vault.test.internal",
    "VAULT_ROLE_ID": "role-123",
    "VAULT_SECRET_ID": "s3cret-value",
    "WINRM_JEA_ALLOWED_HOSTS": "prn-srv-01, wks-0142",
    "WINRM_JEA_CONFIGURATION_NAME": "EloneExecEngine",
    "WINRM_JEA_CREDENTIAL_PATH": "kv/elone/winrm",
    "SERVICENOW_INSTANCE_URL": "https://dev00000.service-now.com",
    "SERVICENOW_CREDENTIAL_PATH": "kv/elone/servicenow",
    "TESTLAB_SMOKE_HOST": "prn-srv-01",
    "TESTLAB_SMOKE_SERVICE": "Spooler",
    "TESTLAB_SMOKE_INCIDENT": "INC0010001",
}


def _preflight():
    path = ROOT / "scripts" / "preflight_testlab.py"
    spec = importlib.util.spec_from_file_location("preflight_testlab", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_complete_environment_is_ready():
    report = _preflight().evaluate(READY_ENV)
    assert report["ready"] is True
    assert report["errors"] == []


def test_missing_credential_is_reported():
    env = dict(READY_ENV)
    env.pop("VAULT_SECRET_ID")
    report = _preflight().evaluate(env)

    assert report["ready"] is False
    assert any("VAULT_SECRET_ID" in error for error in report["errors"])


def test_adapter_mode_must_be_test_lab():
    env = dict(READY_ENV, ELONE_ADAPTER_MODE="mock")
    report = _preflight().evaluate(env)

    assert report["ready"] is False
    assert any("ELONE_ADAPTER_MODE" in error for error in report["errors"])


def test_smoke_host_must_be_on_the_allowlist():
    env = dict(READY_ENV, TESTLAB_SMOKE_HOST="rogue-host")
    report = _preflight().evaluate(env)

    assert report["ready"] is False
    assert any("not in WINRM_JEA_ALLOWED_HOSTS" in error for error in report["errors"])


def test_urls_must_use_https():
    env = dict(READY_ENV, SERVICENOW_INSTANCE_URL="http://dev00000.service-now.com")
    report = _preflight().evaluate(env)

    assert report["ready"] is False
    assert any("must start with https://" in error for error in report["errors"])


def test_report_never_contains_secret_values():
    report = _preflight().evaluate(READY_ENV)
    rendered = json.dumps(report)

    assert "s3cret-value" not in rendered
    assert "<set>" in rendered
