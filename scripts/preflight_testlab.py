#!/usr/bin/env python3
"""Preflight for the approved test-lab smoke checks (completion plan section 6).

Checks the environment the live adapters need, without calling the lab and
without printing secret values. Use it before running:

    python scripts/preflight_testlab.py
    python -m pytest tests/tools/test_testlab_live.py -v -s

Options:
    --json       machine-readable report
    --template   print a PowerShell template with placeholders

Exit codes: 0 = ready, 2 = missing or invalid settings.

The variables and their meaning are documented in
tools/adapters/real/config.py and tests/tools/test_testlab_live.py.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any, Mapping

HTTPS = re.compile(r"^https://", re.IGNORECASE)
HOSTNAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
SECRET_NAME = re.compile(r"SECRET|TOKEN|PASSWORD", re.IGNORECASE)


def _get(env: Mapping[str, str], key: str) -> str:
    return (env.get(key) or "").strip()


def evaluate(env: Mapping[str, str]) -> dict[str, Any]:
    """Return a report describing whether the live smoke tests can run."""
    checks: list[dict[str, Any]] = []
    errors: list[str] = []
    warnings: list[str] = []

    def require(key: str, reason: str) -> str:
        value = _get(env, key)
        ok = bool(value)
        checks.append({"key": key, "ok": ok, "value": _mask(key, value), "reason": reason})
        if not ok:
            errors.append(f"{key} is not set ({reason})")
        return value

    def check(key: str, ok: bool, value: str, reason: str) -> None:
        checks.append({"key": key, "ok": ok, "value": _mask(key, value), "reason": reason})
        if not ok:
            errors.append(f"{key}: {reason}")

    # --- mode ---
    live = _get(env, "ELONE_TESTLAB_LIVE")
    check("ELONE_TESTLAB_LIVE", live == "1", live, "must be '1' to enable the live pytest module")
    mode = _get(env, "ELONE_ADAPTER_MODE").lower()
    check("ELONE_ADAPTER_MODE", mode == "test_lab", mode, "must be 'test_lab'; real adapters fail closed otherwise")

    # --- Vault ---
    vault_addr = require("VAULT_ADDR", "Vault address, https://...")
    if vault_addr and not HTTPS.match(vault_addr):
        errors.append("VAULT_ADDR: must start with https://")
    require("VAULT_ROLE_ID", "AppRole role id")
    secret_id = _get(env, "VAULT_SECRET_ID")
    secret_file = _get(env, "VAULT_SECRET_ID_FILE")
    secret_ok = bool(secret_id or secret_file)
    checks.append({
        "key": "VAULT_SECRET_ID / VAULT_SECRET_ID_FILE",
        "ok": secret_ok,
        "value": "<set>" if secret_ok else "<not set>",
        "reason": "AppRole secret id",
    })
    if not secret_ok:
        errors.append("VAULT_SECRET_ID or VAULT_SECRET_ID_FILE is not set (AppRole secret id)")
    elif secret_file and not Path(secret_file).is_file():
        errors.append(f"VAULT_SECRET_ID_FILE does not exist: {secret_file}")

    # --- WinRM JEA ---
    allowed_raw = require("WINRM_JEA_ALLOWED_HOSTS", "comma-separated allowlisted test-lab hosts")
    require("WINRM_JEA_CONFIGURATION_NAME", "JEA session configuration name")
    require("WINRM_JEA_CREDENTIAL_PATH", "Vault path of the JEA service account secret")
    hosts = [host.strip().lower() for host in allowed_raw.split(",") if host.strip()]
    for host in hosts:
        if not HOSTNAME.match(host) or len(host) > 253:
            errors.append(f"WINRM_JEA_ALLOWED_HOSTS: '{host}' is not a valid hostname")
    port = _get(env, "WINRM_JEA_PORT") or "5986"
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        errors.append(f"WINRM_JEA_PORT: '{port}' is not a valid port")
    auth = (_get(env, "WINRM_JEA_AUTH") or "negotiate").lower()
    if auth not in {"negotiate", "kerberos"}:
        errors.append(f"WINRM_JEA_AUTH: '{auth}' must be negotiate or kerberos")

    # --- ServiceNow ---
    snow_url = require("SERVICENOW_INSTANCE_URL", "ServiceNow developer instance, https://...")
    if snow_url and not HTTPS.match(snow_url):
        errors.append("SERVICENOW_INSTANCE_URL: must start with https://")
    require("SERVICENOW_CREDENTIAL_PATH", "Vault path of the ServiceNow integration credential")
    kind = (_get(env, "SERVICENOW_CREDENTIAL_KIND") or "PASSWORD").upper()
    if kind not in {"PASSWORD", "TOKEN"}:
        errors.append(f"SERVICENOW_CREDENTIAL_KIND: '{kind}' must be PASSWORD or TOKEN")

    # --- smoke inputs ---
    smoke_host = require("TESTLAB_SMOKE_HOST", "allowlisted host for the read-only service check")
    require("TESTLAB_SMOKE_SERVICE", "service the JEA role may read")
    require("TESTLAB_SMOKE_INCIDENT", "incident number on the ServiceNow dev instance")
    if smoke_host and hosts and smoke_host.lower() not in hosts:
        errors.append(
            f"TESTLAB_SMOKE_HOST '{smoke_host}' is not in WINRM_JEA_ALLOWED_HOSTS "
            f"({', '.join(hosts)})"
        )
    incident = _get(env, "TESTLAB_SMOKE_INCIDENT")
    if incident and not incident.upper().startswith("INC"):
        warnings.append(f"TESTLAB_SMOKE_INCIDENT '{incident}' does not look like a ServiceNow incident number")

    # --- optional ---
    for key, consequence in (
        ("WINRM_JEA_GRANTED_SCOPES", "discovery will block change steps until the JEA scopes are declared"),
        ("SERVICENOW_GRANTED_SCOPES", "discovery will block ServiceNow writes until the scopes are declared"),
        ("WINRM_JEA_CACERT", "the system trust store will be used for WinRM TLS"),
        ("SERVICENOW_CACERT", "the system trust store will be used for ServiceNow TLS"),
    ):
        if not _get(env, key):
            warnings.append(f"{key} is not set - {consequence}")

    return {"ready": not errors, "errors": errors, "warnings": warnings, "checks": checks}


def _mask(key: str, value: str) -> str:
    if not value:
        return "<not set>"
    if SECRET_NAME.search(key):
        return "<set>"
    return value


def _template() -> str:
    return """# Test-lab bootstrap template — fill in, do not commit.
$env:ELONE_TESTLAB_LIVE     = "1"
$env:ELONE_ADAPTER_MODE     = "test_lab"

$env:VAULT_ADDR             = "https://vault.example.internal"
$env:VAULT_ROLE_ID          = "<role-id>"
$env:VAULT_SECRET_ID_FILE   = "C:\\secrets\\vault-secret-id"   # or $env:VAULT_SECRET_ID

$env:WINRM_JEA_ALLOWED_HOSTS       = "<host1>,<host2>"
$env:WINRM_JEA_CONFIGURATION_NAME  = "EloneExecEngine"
$env:WINRM_JEA_CREDENTIAL_PATH     = "kv/elone/winrm"
$env:WINRM_JEA_GRANTED_SCOPES      = "service.read,service.restart,dns.read,dns.flush"

$env:SERVICENOW_INSTANCE_URL       = "https://dev00000.service-now.com"
$env:SERVICENOW_CREDENTIAL_PATH    = "kv/elone/servicenow"
$env:SERVICENOW_CREDENTIAL_KIND    = "PASSWORD"
$env:SERVICENOW_GRANTED_SCOPES     = "incident.read,incident.write"

$env:TESTLAB_SMOKE_HOST     = "<host1>"
$env:TESTLAB_SMOKE_SERVICE  = "Spooler"
$env:TESTLAB_SMOKE_INCIDENT = "INC0010001"

python scripts/preflight_testlab.py
python -m pytest tests/tools/test_testlab_live.py -v -s
"""


def main() -> int:
    parser = argparse.ArgumentParser(description="Check test-lab settings for the live smoke tests.")
    parser.add_argument("--json", action="store_true", help="print a machine-readable report")
    parser.add_argument("--template", action="store_true", help="print a PowerShell bootstrap template")
    args = parser.parse_args()

    if args.template:
        print(_template())
        return 0

    import os

    report = evaluate(os.environ)

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["ready"] else 2

    print("Test-lab preflight (completion plan section 6)")
    print("=" * 48)
    for check in report["checks"]:
        status = "OK  " if check["ok"] else "FAIL"
        print(f"[{status}] {check['key']} = {_mask(check['key'], str(check['value']))}")

    if report["warnings"]:
        print("\nWarnings")
        for warning in report["warnings"]:
            print(f"  - {warning}")

    if report["errors"]:
        print("\nProblems")
        for error in report["errors"]:
            print(f"  - {error}")

    print("\nPlanned calls (read-only)")
    print("  1. winrm_jea.get_service(name=$TESTLAB_SMOKE_SERVICE, target_host=$TESTLAB_SMOKE_HOST)")
    print("  2. servicenow.get_incident(incident_number=$TESTLAB_SMOKE_INCIDENT)")
    print("\nThen run:")
    print("  python -m pytest tests/tools/test_testlab_live.py -v -s")

    if report["ready"]:
        print("\nResult: READY")
        return 0
    print(f"\nResult: NOT READY - {len(report['errors'])} problem(s)")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
