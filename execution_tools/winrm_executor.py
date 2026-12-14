"""Run a command locally or over WinRM. Never elevates: privileged work belongs on a JEA endpoint."""

import os
import re
import socket
import subprocess
from typing import Any, Dict, Tuple
# pyrefly: ignore [missing-import]
import winrm

from shared.environment import DevOnlyFeatureError, require_dev

WINRM_CA_BUNDLE_ENV = "ELONE_WINRM_CA_BUNDLE"
INSECURE_WINRM_ENV = "ELONE_DEV_ALLOW_INSECURE_WINRM"


class WinRMTransportRefused(Exception):
    """The WinRM transport settings are unsafe for this environment; nothing is sent."""


def winrm_endpoint_settings(resolved_target: str) -> Tuple[str, Dict[str, Any]]:
    """HTTPS on 5986 with certificate validation; plain HTTP 5985 only in dev when allowed.

    The CA bundle comes from ELONE_WINRM_CA_BUNDLE (else the system store).
    ELONE_DEV_ALLOW_INSECURE_WINRM=true allows http/5985 with no certificate check, in dev only.
    """
    if (os.environ.get(INSECURE_WINRM_ENV) or "").strip().lower() == "true":
        try:
            require_dev(INSECURE_WINRM_ENV)
        except DevOnlyFeatureError as exc:
            raise WinRMTransportRefused(str(exc)) from exc
        return f"http://{resolved_target}:5985/wsman", {"server_cert_validation": "ignore"}
    kwargs: Dict[str, Any] = {"server_cert_validation": "validate"}
    ca_bundle = (os.environ.get(WINRM_CA_BUNDLE_ENV) or "").strip()
    if ca_bundle:
        if not os.path.isfile(ca_bundle):
            raise WinRMTransportRefused(f"{WINRM_CA_BUNDLE_ENV} does not point to a readable CA bundle")
        kwargs["ca_trust_path"] = ca_bundle
    return f"https://{resolved_target}:5986/wsman", kwargs


def resolve_remote_target(hostname: str) -> str:
    """Attempts to resolve target hostname to IP or mDNS (.local) if standard resolution fails."""
    if not hostname or hostname in ("localhost", "127.0.0.1"):
        return hostname

    # 1. Check if already an IP address
    if re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$", hostname):
        return hostname

    # 2. Try standard socket DNS resolution
    try:
        socket.gethostbyname(hostname)
        return hostname
    except Exception:
        pass

    # 3. Fallback to mDNS (.local) for local network workstations (e.g. WKS-103 -> WKS-103.local)
    try:
        mdns_name = f"{hostname.rstrip('.')}.local"
        socket.gethostbyname(mdns_name)
        return mdns_name
    except Exception:
        pass

    return hostname


def run_remote_command(
    hostname: str,
    command: str,
    shell: str = "powershell",
    username: str = None,
    password: str = None,
    timeout_seconds: int = 90,
    elevated: bool = False,
) -> Dict[str, Any]:
    """Executes a shell comman';0d deterministically on a target machine.

    Dynamically resolves local vs remote machine using socket DNS, COMPUTERNAME, and local IP.
    If target matches local machine, uses direct local subprocess execution (0 network overhead).
    For remote hosts, connects via PyWinRM over HTTPS (port 5986) with certificate validation;
    plain HTTP 5985 only in dev with ELONE_DEV_ALLOW_INSECURE_WINRM=true.
    Never elevates: a command that needs administrator rights fails with a clear message,
    because privileged actions must go through a JEA endpoint that grants that capability.
    Credentials must be passed in (from the vault or the dev credentials file); there is no default.
    """
    if not hostname or not isinstance(hostname, str):
        hostname = "localhost"
    if not command or not isinstance(command, str):
        command = ""

    host_lower = hostname.lower()
    local_comp_name = os.environ.get("COMPUTERNAME", "").lower()

    # Dynamic local host resolution (socket DNS, host FQDN, local IP, COMPUTERNAME)
    try:
        local_host = socket.gethostname().lower()
        local_fqdn = socket.getfqdn().lower()
        local_ip = socket.gethostbyname(local_host)
    except Exception:
        local_host = local_fqdn = local_ip = ""

    local_identifiers = {
        "localhost", "127.0.0.1", "::1", "target_machine",
        local_comp_name, local_host, local_fqdn, local_ip
    }
    local_identifiers.discard("")

    is_local = host_lower in local_identifiers

    if elevated:
        return _needs_jea_result(command, hostname, "Elevated execution was requested")

    # Local host execution path (0 network overhead, 100% native execution)
    if is_local:
        try:
            if os.name != "nt":
                cmd_list = ["bash" if shell == "bash" else "sh", "-c", command]
            elif shell == "powershell":
                cmd_list = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command]
            else:
                cmd_list = ["cmd.exe", "/c", command]

            completed = subprocess.run(
                cmd_list,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )

            stdout = completed.stdout.strip()
            stderr = completed.stderr.strip()
            exit_code = completed.returncode

            if exit_code in (3, 5) or "access is denied" in stderr.lower() or "privileges" in stderr.lower():
                return _needs_jea_result(command, hostname, stderr or f"Exit code {exit_code}", exit_code=exit_code)

            return {
                "success": exit_code == 0,
                "exit_code": exit_code,
                "stdout": stdout,
                "stderr": stderr,
                "command": command,
                "hostname": hostname,
            }
        except Exception as e:
            return {
                "success": False,
                "exit_code": -1,
                "stdout": "",
                "stderr": f"[Local Process Error]: {str(e)}",
                "command": command,
                "hostname": hostname,
                "error": str(e),
            }

    # Remote host execution path via PyWinRM with dynamic target resolution fallback
    if not username or not password:
        return {
            "success": False,
            "exit_code": -1,
            "stdout": "",
            "stderr": "No credential available for this host; credentials come only from the vault",
            "command": command,
            "hostname": hostname,
            "error": "CREDENTIAL_MISSING",
        }
    user, pwd = username, password
    resolved_target = resolve_remote_target(hostname)
    try:
        endpoint, tls_kwargs = winrm_endpoint_settings(resolved_target)
    except WinRMTransportRefused as exc:
        return {
            "success": False,
            "exit_code": -1,
            "stdout": "",
            "stderr": f"Insecure WinRM transport refused: {exc}",
            "command": command,
            "hostname": hostname,
            "error": "WINRM_TRANSPORT_REFUSED",
        }

    user_formats = [user]
    if "\\" not in user and "@" not in user:
        user_formats.append(f"{hostname}\\{user}")
        user_formats.append(f".\\{user}")

    last_error = None
    for try_user in user_formats:
        try:
            op_timeout = max(10, timeout_seconds)
            read_timeout = op_timeout + 10

            session = winrm.Session(
                target=endpoint,
                auth=(try_user, pwd),
                transport="ntlm",
                **tls_kwargs,
                read_timeout_sec=read_timeout,
                operation_timeout_sec=op_timeout,
            )

            shell = "powershell" if not shell or shell.lower() == "cmd" else shell
            if shell == "powershell":
                ps_script = f"[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n{command}"
                result = session.run_ps(ps_script)
            else:
                result = session.run_cmd(command)

            stdout = result.std_out.decode("utf-8", errors="replace").strip()
            stderr = result.std_err.decode("utf-8", errors="replace").strip()

            return {
                "success": result.status_code == 0,
                "exit_code": result.status_code,
                "stdout": stdout,
                "stderr": stderr,
                "command": command,
                "hostname": hostname,
            }
        except Exception as e:
            last_error = e

    return {
        "success": False,
        "exit_code": -1,
        "stdout": "",
        "stderr": f"[WinRM Connection Error]: {str(last_error)}",
        "command": command,
        "hostname": hostname,
        "error": str(last_error),
    }


def _needs_jea_result(command: str, hostname: str, reason: str, exit_code: int = 5) -> Dict[str, Any]:
    """A clear, non-retryable failure for anything that would need local elevation."""
    return {
        "success": False,
        "exit_code": exit_code or 5,
        "stdout": "",
        "stderr": f"Command needs elevated rights: it needs a JEA endpoint with this capability ({reason[:200]})",
        "command": command,
        "hostname": hostname,
    }
