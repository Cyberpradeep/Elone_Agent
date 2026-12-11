"""Offline validation of the JEA deployment artifacts (B3, completion plan section 6).

These tests need neither the test lab nor credentials. They prove that the JEA
session configuration and role capability are internally consistent and that
the WinRM adapter cannot ask for a cmdlet the endpoint does not expose.

They do NOT prove live connectivity. That remains the job of
tests/tools/test_testlab_live.py, which is skipped without the lab.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SESSION_CONFIG = ROOT / "deploy" / "jea" / "EloneExecEngine.pssc"
ROLE_CAPABILITY = ROOT / "deploy" / "jea" / "RoleCapabilities" / "EloneExecOps.psrc"
WINRM_ADAPTER = ROOT / "tools" / "adapters" / "real" / "winrm_jea.py"

EXPECTED_CMDLETS = {
    "Get-Service",
    "Restart-Service",
    "Resolve-DnsName",
    "Clear-DnsClientCache",
}
EXPECTED_OPERATIONS = {"get_service", "restart_service", "nslookup", "flush_dns"}


def _text(path: Path) -> str:
    """Read a PowerShell data file with comments removed."""
    return "\n".join(line.split("#", 1)[0] for line in path.read_text(encoding="utf-8").splitlines())


def _setting(text: str, key: str) -> str:
    match = re.search(rf"^\s*{re.escape(key)}\s*=\s*(.+?)\s*$", text, re.MULTILINE)
    return match.group(1).strip() if match else ""


def test_session_configuration_is_restricted_audited_and_virtual_account():
    text = _text(SESSION_CONFIG)

    assert _setting(text, "SchemaVersion") == "'2.0.0.0'"
    assert _setting(text, "SessionType") == "'RestrictedRemoteServer'"
    assert _setting(text, "RunAsVirtualAccount").lower() == "$true"
    assert "TranscriptDirectory" in text
    assert "EloneJEA" in text
    assert "RoleCapabilities = 'EloneExecOps'" in text

    # No escape hatches: scripts, functions and aliases must stay invisible.
    for forbidden in ("FunctionDefinitions", "ScriptsToProcess", "VisibleFunctions", "VisibleAliases"):
        assert forbidden not in text
    assert "FullLanguage" not in text


def test_role_group_is_left_as_a_deployment_placeholder():
    text = _text(SESSION_CONFIG)
    assert "<DOMAIN>\\<GROUP>" in text, "the role group must be replaced during deployment, not committed"


def test_role_capability_exposes_exactly_the_needed_cmdlets():
    text = _text(ROLE_CAPABILITY)
    block = text[text.index("VisibleCmdlets"):]

    exposed = set(re.findall(r"'([A-Za-z]+-[A-Za-z]+)'", block))
    assert exposed == EXPECTED_CMDLETS

    for forbidden in ("VisibleFunctions", "VisibleAliases", "ScriptsToProcess", "FunctionDefinitions"):
        assert forbidden not in text


def test_parameter_values_are_restricted_to_the_pilot_scope():
    text = _text(ROLE_CAPABILITY)

    assert re.search(r"Name\s*=\s*'Get-Service'.*?ValidateSet\s*=\s*'Spooler',\s*'Dnscache',\s*'MSSQLSERVER'", text, re.S)
    assert re.search(r"Name\s*=\s*'Restart-Service'.*?ValidateSet\s*=\s*'Spooler',\s*'MSSQLSERVER'", text, re.S)
    assert re.search(r"ValidatePattern\s*=\s*'\^\[A-Za-z0-9\.-\]\{1,253\}\$'", text)
    assert re.search(r"ValidateSet\s*=\s*'A_AAAA'", text)
    assert "@{ Name = 'DnsOnly' }" in text


def test_adapter_only_uses_allowlisted_cmdlets():
    source = WINRM_ADAPTER.read_text(encoding="utf-8")
    used = set(re.findall(r'PSCommand\(\s*"([^"]+)"', source))

    assert used == EXPECTED_CMDLETS, (
        "the adapter and the JEA role capability have drifted; "
        f"adapter uses {sorted(used)}, JEA exposes {sorted(EXPECTED_CMDLETS)}"
    )


def test_tool_spec_operations_stay_inside_the_jea_scope():
    from tools.registry.specs import WINRM_JEA

    operations = {operation.name for operation in WINRM_JEA.operations}
    assert operations == EXPECTED_OPERATIONS
