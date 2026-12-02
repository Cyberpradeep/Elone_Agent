"""Tests for the real WinRM JEA adapter using a fake PowerShell runner (no network)."""

import pytest

from contracts.execution import InvocationOutcomeEnum
from tools.adapters.base import AdapterError, AdapterTimeout, invoke_adapter
from tools.adapters.real.config import WinRMJEAConfig
from tools.adapters.real.winrm_jea import PSCommand, PSResult, PowerShellRunner, PypsrpRunner, WinRMJEAAdapter
from tools.credentials import CredentialBinding, CredentialBroker, CredentialKindEnum, InMemorySecretSource

CONFIG = WinRMJEAConfig(
    allowed_hosts=["PRN-SRV-01", "wks-0142"],
    configuration_name="EloneExecEngine",
    credential_path="kv/winrm",
    granted_scopes=["service.read", "service.restart", "dns.read", "dns.flush"],
)


class FakeRunner(PowerShellRunner):
    """Records commands and replays scripted results, one list of PSResult per run() call."""

    def __init__(self, *scripted):
        self.scripted = list(scripted)
        self.runs = []

    def run(self, host, credential, commands, timeout):
        self.runs.append({"host": host, "commands": commands, "timeout": timeout, "user": credential.username})
        result = self.scripted.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class PSObject:
    """Shape of a pypsrp deserialized object: properties in adapted_properties, enums with to_string."""

    def __init__(self, **props):
        self.adapted_properties = props


class PSEnum:
    def __init__(self, text):
        self.to_string = text


def _service(name, status, start="Automatic"):
    return PSObject(Name=name, Status=PSEnum(status), StartType=PSEnum(start))


@pytest.fixture
def broker():
    return CredentialBroker(
        InMemorySecretSource({"kv/winrm": {"username": "svc_jea", "password": "P@ss"}}),
        [CredentialBinding(tool_name="winrm_jea", path="kv/winrm", kind=CredentialKindEnum.PASSWORD)],
    )


def _invoke(runner, broker, operation, params):
    adapter = WinRMJEAAdapter(CONFIG, runner=runner)
    with broker.step_credential("winrm_jea", operation, "INC-2041", 1) as cred:
        return invoke_adapter(adapter, operation, params, credential=cred)


def test_get_service_maps_powershell_object(broker):
    runner = FakeRunner([PSResult(output=[_service("Spooler", "Stopped")], errors=[])])
    res = _invoke(runner, broker, "get_service", {"name": "Spooler", "target_host": "PRN-SRV-01"})
    assert res.outcome == InvocationOutcomeEnum.SUCCESS
    assert res.output == {"name": "Spooler", "status": "STOPPED", "start_type": "AUTOMATIC"}
    (run,) = runner.runs
    assert run["commands"] == [PSCommand("Get-Service", {"Name": "Spooler"})]
    assert run["user"] == "svc_jea"
    assert run["timeout"] == 30


def test_numeric_enum_values_are_mapped(broker):
    obj = PSObject(Name="Spooler", Status=4, StartType=3)
    runner = FakeRunner([PSResult(output=[obj], errors=[])])
    res = _invoke(runner, broker, "get_service", {"name": "Spooler", "target_host": "PRN-SRV-01"})
    assert res.output["status"] == "RUNNING" and res.output["start_type"] == "MANUAL"


def test_restart_reads_before_and_after_with_structured_commands(broker):
    # One run() call with three commands, so the fake returns three results at once
    runner = FakeRunner([
        PSResult(output=[_service("Spooler", "Stopped")], errors=[]),
        PSResult(output=[], errors=[]),
        PSResult(output=[_service("Spooler", "Running")], errors=[]),
    ])
    res = _invoke(runner, broker, "restart_service", {"name": "Spooler", "target_host": "PRN-SRV-01"})
    assert res.output == {"name": "Spooler", "previous_status": "STOPPED", "status": "RUNNING"}
    commands = runner.runs[0]["commands"]
    assert [c.cmdlet for c in commands] == ["Get-Service", "Restart-Service", "Get-Service"]
    assert all(c.parameters == {"Name": "Spooler"} for c in commands)
    assert runner.runs[0]["timeout"] == 60  # restart_service override from the ToolSpec


def test_host_outside_allowlist_is_never_contacted(broker):
    runner = FakeRunner()
    res = _invoke(runner, broker, "get_service", {"name": "Spooler", "target_host": "PROD-DC-01"})
    assert (res.outcome, res.error_code) == (InvocationOutcomeEnum.FAILED, "TARGET_OUT_OF_SCOPE")
    assert runner.runs == []


def test_allowlist_is_case_insensitive(broker):
    runner = FakeRunner([PSResult(output=[_service("Spooler", "Running")], errors=[])])
    res = _invoke(runner, broker, "get_service", {"name": "Spooler", "target_host": "prn-srv-01"})
    assert res.outcome == InvocationOutcomeEnum.SUCCESS


@pytest.mark.parametrize(
    "error,code",
    [
        ("Cannot find any service with service name 'Spooler'.", "SERVICE_NOT_FOUND"),
        ("The term 'Stop-Computer' is not recognized as the name of a cmdlet", "JEA_COMMAND_NOT_ALLOWED"),
        ("Cannot validate argument on parameter 'Name'. The argument does not belong to the set", "JEA_PARAMETER_NOT_ALLOWED"),
        ("Service 'Spooler' cannot be opened: Access is denied", "ACCESS_DENIED"),
        ("Something unexpected", "POWERSHELL_ERROR"),
    ],
)
def test_powershell_errors_are_classified(broker, error, code):
    runner = FakeRunner([PSResult(output=[], errors=[error])])
    res = _invoke(runner, broker, "get_service", {"name": "Spooler", "target_host": "PRN-SRV-01"})
    assert (res.outcome, res.error_code) == (InvocationOutcomeEnum.FAILED, code)


def test_error_text_is_redacted(broker):
    runner = FakeRunner([PSResult(output=[], errors=["failed with password=Hunter2!"])])
    res = _invoke(runner, broker, "get_service", {"name": "Spooler", "target_host": "PRN-SRV-01"})
    assert "Hunter2!" not in res.error_message


def test_nslookup_resolves_and_unknown_name_is_not_an_error(broker):
    runner = FakeRunner(
        [PSResult(output=[PSObject(IPAddress="10.20.0.1"), PSObject(Name="cname-only")], errors=[])],
        [PSResult(output=[], errors=["gateway.bad : DNS name does not exist"])],
    )
    ok = _invoke(runner, broker, "nslookup", {"target_host": "WKS-0142", "target": "gateway.local"})
    assert ok.output["resolved"] is True and ok.output["addresses"] == ["10.20.0.1"]
    command = runner.runs[0]["commands"][0]
    assert command == PSCommand("Resolve-DnsName", {"Name": "gateway.local", "Type": "A_AAAA"}, ("DnsOnly",))

    missing = _invoke(runner, broker, "nslookup", {"target_host": "WKS-0142", "target": "gateway.bad"})
    assert missing.outcome == InvocationOutcomeEnum.SUCCESS
    assert missing.output["resolved"] is False and missing.output["addresses"] == []


def test_flush_dns(broker):
    runner = FakeRunner([PSResult(output=[], errors=[])])
    res = _invoke(runner, broker, "flush_dns", {"target_host": "WKS-0142"})
    assert res.output == {"flushed": True}
    assert runner.runs[0]["commands"] == [PSCommand("Clear-DnsClientCache")]


def test_transport_timeout_is_unknown_outcome(broker):
    runner = FakeRunner(AdapterTimeout("UPSTREAM_TIMEOUT", "WinRM call timed out"))
    res = _invoke(runner, broker, "restart_service", {"name": "Spooler", "target_host": "PRN-SRV-01"})
    assert (res.outcome, res.error_code) == (InvocationOutcomeEnum.TIMEOUT_UNKNOWN, "UPSTREAM_TIMEOUT")


def test_unreachable_host_is_failure(broker):
    runner = FakeRunner(AdapterError("HOST_UNREACHABLE", "no route"))
    res = _invoke(runner, broker, "get_service", {"name": "Spooler", "target_host": "PRN-SRV-01"})
    assert res.error_code == "HOST_UNREACHABLE"


def test_empty_result_is_failure_not_success(broker):
    runner = FakeRunner([PSResult(output=[], errors=[])])
    res = _invoke(runner, broker, "get_service", {"name": "Spooler", "target_host": "PRN-SRV-01"})
    assert (res.outcome, res.error_code) == (InvocationOutcomeEnum.FAILED, "EMPTY_RESULT")


def test_real_adapter_refuses_call_without_credential():
    res = invoke_adapter(WinRMJEAAdapter(CONFIG, runner=FakeRunner()), "get_service",
                         {"name": "Spooler", "target_host": "PRN-SRV-01"})
    assert res.error_code == "CREDENTIAL_MISSING"


def test_pypsrp_runner_rejects_token_credentials():
    broker = CredentialBroker(
        InMemorySecretSource({"kv/t": {"token": "x"}}),
        [CredentialBinding(tool_name="winrm_jea", path="kv/t", kind=CredentialKindEnum.TOKEN, secret_key="token")],
    )
    cred = broker.issue("winrm_jea", "get_service", "INC-2041", 1)
    with pytest.raises(AdapterError) as e:
        PypsrpRunner(CONFIG).run("PRN-SRV-01", cred, [PSCommand("Get-Service", {"Name": "Spooler"})], 5)
    assert e.value.code == "CREDENTIAL_KIND_UNSUPPORTED"
