"""Real WinRM JEA Adapter (B3, test lab only).

Connects over HTTPS (port 5986) with PowerShell Remoting (PSRP) to a JEA
session configuration on the target. JEA only exposes the cmdlets and
parameter values its role capability allows, and runs them under a virtual
account, so this adapter cannot escalate privileges.

Commands are built as cmdlet + named parameters (PSCommand). No script text
is ever assembled from strings, so parameter values cannot inject code.
"""

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from contracts.adapters import FlushDnsInput, GetServiceInput, NslookupInput, RestartServiceInput
from tools.adapters.base import Adapter, AdapterError, AdapterTimeout, RawReply
from tools.adapters.real.config import WinRMJEAConfig
from tools.adapters.redaction import redact_text
from tools.credentials.broker import CredentialKindEnum, StepCredential
from tools.registry.specs import WINRM_JEA

logger = logging.getLogger(__name__)

# ServiceControllerStatus and ServiceStartMode, as names and as numeric values
SERVICE_STATUS_MAP = {
    "stopped": "STOPPED", "1": "STOPPED",
    "startpending": "START_PENDING", "2": "START_PENDING",
    "stoppending": "STOP_PENDING", "3": "STOP_PENDING",
    "running": "RUNNING", "4": "RUNNING",
    "continuepending": "START_PENDING", "5": "START_PENDING",
    "pausepending": "STOP_PENDING", "6": "STOP_PENDING",
    "paused": "PAUSED", "7": "PAUSED",
}
START_TYPE_MAP = {"automatic": "AUTOMATIC", "2": "AUTOMATIC", "manual": "MANUAL", "3": "MANUAL",
                  "disabled": "DISABLED", "4": "DISABLED"}

ERROR_PATTERNS: List[Tuple[str, str]] = [
    ("cannot find any service", "SERVICE_NOT_FOUND"),
    ("is not recognized as", "JEA_COMMAND_NOT_ALLOWED"),
    ("cannot validate argument", "JEA_PARAMETER_NOT_ALLOWED"),
    ("does not belong to the set", "JEA_PARAMETER_NOT_ALLOWED"),
    ("access is denied", "ACCESS_DENIED"),
    ("cannot open", "ACCESS_DENIED"),
    ("dns name does not exist", "DNS_NAME_NOT_FOUND"),
]


@dataclass(frozen=True)
class PSCommand:
    """One cmdlet with named parameters. Switches are parameters with no value."""

    cmdlet: str
    parameters: Dict[str, Any] = field(default_factory=dict)
    switches: Tuple[str, ...] = ()


@dataclass
class PSResult:
    output: List[Any]
    errors: List[str]


class PowerShellRunner(ABC):
    """Runs a sequence of commands in one remote JEA session."""

    @abstractmethod
    def run(self, host: str, credential: StepCredential, commands: List[PSCommand], timeout: int) -> List[PSResult]:
        """Return one PSResult per command executed. Stops after the first command with errors."""


class PypsrpRunner(PowerShellRunner):
    """PowerShell Remoting over WinRM HTTPS using pypsrp."""

    def __init__(self, config: WinRMJEAConfig):
        self.config = config

    def run(self, host: str, credential: StepCredential, commands: List[PSCommand], timeout: int) -> List[PSResult]:
        from pypsrp.exceptions import AuthenticationError, WinRMTransportError, WSManFaultError
        from pypsrp.powershell import PowerShell, RunspacePool
        from pypsrp.wsman import WSMan
        import requests

        if credential.kind != CredentialKindEnum.PASSWORD:
            raise AdapterError("CREDENTIAL_KIND_UNSUPPORTED", "WinRM JEA needs a username and password credential")

        wsman = WSMan(
            host,
            port=self.config.port,
            ssl=True,
            auth=self.config.auth,
            username=credential.username,
            password=credential.secret.get_secret_value(),
            cert_validation=self.config.ca_cert or True,
            connection_timeout=timeout,
            read_timeout=timeout + 5,
            operation_timeout=timeout,
            encryption="auto",
        )
        results: List[PSResult] = []
        try:
            with wsman, RunspacePool(wsman, configuration_name=self.config.configuration_name) as pool:
                for command in commands:
                    ps = PowerShell(pool)
                    ps.add_cmdlet(command.cmdlet)
                    for name, value in command.parameters.items():
                        ps.add_parameter(name, value)
                    for switch in command.switches:
                        ps.add_parameter(switch)
                    ps.invoke()
                    errors = [str(record) for record in ps.streams.error] if ps.had_errors else []
                    results.append(PSResult(output=list(ps.output), errors=errors))
                    if errors:
                        break
        except AuthenticationError as e:
            raise AdapterError("AUTH_FAILED", f"Authentication to {host} failed") from e
        except requests.exceptions.Timeout as e:
            raise AdapterTimeout("UPSTREAM_TIMEOUT", f"WinRM call to {host} timed out") from e
        except (requests.exceptions.ConnectionError, WinRMTransportError) as e:
            raise AdapterError("HOST_UNREACHABLE", f"Cannot reach the JEA endpoint on {host}") from e
        except WSManFaultError as e:
            raise AdapterError("JEA_ENDPOINT_ERROR", f"WS-Management fault from {host}: {e.code}") from e
        return results


def _text(value: Any) -> Optional[str]:
    """Plain text of a PowerShell value (string, enum object or number)."""
    if value is None:
        return None
    to_string = getattr(value, "to_string", None)
    if to_string:
        return str(to_string)
    return str(value)


def _prop(obj: Any, name: str) -> Any:
    """Read a property from a deserialized PowerShell object or a dict."""
    if isinstance(obj, dict):
        return obj.get(name)
    for attr in ("adapted_properties", "extended_properties", "property_sets"):
        props = getattr(obj, attr, None)
        if isinstance(props, dict) and name in props:
            return props[name]
    return getattr(obj, name, None)


def _map(value: Any, mapping: Dict[str, str], default: Optional[str]) -> Optional[str]:
    key = (_text(value) or "").replace(" ", "").lower()
    return mapping.get(key, default)


class WinRMJEAAdapter(Adapter):
    """Windows services and DNS on allowlisted test-lab hosts through a JEA endpoint."""

    requires_credential = True

    def __init__(self, config: WinRMJEAConfig, runner: Optional[PowerShellRunner] = None):
        super().__init__(WINRM_JEA)
        self.config = config
        self.runner = runner or PypsrpRunner(config)

    def health_check(self) -> bool:
        # Reachability is proven per host on each call (HOST_UNREACHABLE); probing here would need a credential.
        return bool(self.config.allowed_hosts)

    def call(self, operation: str, request: Any, credential: Optional[StepCredential] = None) -> RawReply:
        if credential is None:
            raise AdapterError("CREDENTIAL_MISSING", "WinRM JEA calls need a per-step credential")
        host = request.target_host
        if not self.config.is_allowed(host):
            raise AdapterError("TARGET_OUT_OF_SCOPE", f"'{host}' is not on the test-lab allowlist")
        handler = getattr(self, f"_op_{operation}", None)
        if handler is None:
            raise AdapterError("OPERATION_NOT_IMPLEMENTED", f"winrm_jea has no handler for '{operation}'")
        return handler(request, credential, self.spec.timeout_for(operation))

    def _run(self, host: str, credential: StepCredential, commands: List[PSCommand], timeout: int,
             tolerate: Tuple[str, ...] = ()) -> List[PSResult]:
        results = self.runner.run(host, credential, commands, timeout)
        for result in results:
            if result.errors:
                code = self._classify(result.errors)
                if code in tolerate:
                    continue
                raise AdapterError(code, redact_text("; ".join(result.errors))[:1000])
        return results

    @staticmethod
    def _classify(errors: List[str]) -> str:
        joined = " ".join(errors).lower()
        for needle, code in ERROR_PATTERNS:
            if needle in joined:
                return code
        return "POWERSHELL_ERROR"

    @staticmethod
    def _service_fields(obj: Any) -> Dict[str, Any]:
        return {
            "name": _text(_prop(obj, "Name")),
            "status": _map(_prop(obj, "Status"), SERVICE_STATUS_MAP, "UNKNOWN"),
            "start_type": _map(_prop(obj, "StartType"), START_TYPE_MAP, None),
        }

    def _single(self, result: PSResult, what: str) -> Any:
        if not result.output:
            raise AdapterError("EMPTY_RESULT", f"{what} returned no object")
        return result.output[0]

    def _op_get_service(self, req: GetServiceInput, cred: StepCredential, timeout: int) -> RawReply:
        (result,) = self._run(req.target_host, cred, [PSCommand("Get-Service", {"Name": req.name})], timeout)
        fields = self._service_fields(self._single(result, "Get-Service"))
        return RawReply(output=fields, raw={"cmdlet": "Get-Service", "host": req.target_host, "result": fields})

    def _op_restart_service(self, req: RestartServiceInput, cred: StepCredential, timeout: int) -> RawReply:
        commands = [
            PSCommand("Get-Service", {"Name": req.name}),
            PSCommand("Restart-Service", {"Name": req.name}),
            PSCommand("Get-Service", {"Name": req.name}),
        ]
        before, _, after = self._run(req.target_host, cred, commands, timeout)
        prev = self._service_fields(self._single(before, "Get-Service"))
        now = self._service_fields(self._single(after, "Get-Service"))
        output = {"name": now["name"], "previous_status": prev["status"], "status": now["status"]}
        return RawReply(output=output, raw={"cmdlet": "Restart-Service", "host": req.target_host, "before": prev,
                                            "after": now})

    def _op_nslookup(self, req: NslookupInput, cred: StepCredential, timeout: int) -> RawReply:
        command = PSCommand("Resolve-DnsName", {"Name": req.target, "Type": "A_AAAA"}, switches=("DnsOnly",))
        results = self._run(req.target_host, cred, [command], timeout, tolerate=("DNS_NAME_NOT_FOUND",))
        result = results[0]
        addresses = [a for a in (_text(_prop(o, "IPAddress")) for o in result.output) if a]
        output = {"target": req.target, "resolved": bool(addresses) and not result.errors, "addresses": addresses}
        return RawReply(output=output, raw={"cmdlet": "Resolve-DnsName", "host": req.target_host,
                                            "answers": addresses, "errors": len(result.errors)})

    def _op_flush_dns(self, req: FlushDnsInput, cred: StepCredential, timeout: int) -> RawReply:
        self._run(req.target_host, cred, [PSCommand("Clear-DnsClientCache")], timeout)
        return RawReply(output={"flushed": True}, raw={"cmdlet": "Clear-DnsClientCache", "host": req.target_host})
