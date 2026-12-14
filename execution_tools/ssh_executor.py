"""Run a command locally or over SSH. Never elevates: privileged work belongs on a JEA endpoint."""

import os
import re
import socket
import subprocess
from typing import Any, Dict, Optional
# pyrefly: ignore [missing-import]
import paramiko

KNOWN_HOSTS_ENV = "ELONE_SSH_KNOWN_HOSTS"


def _ssh_refusal(command: str, hostname: str, code: str, reason: str) -> Dict[str, Any]:
    """A clear, non-retryable refusal: nothing was sent to the host."""
    return {
        "success": False,
        "exit_code": -1,
        "stdout": "",
        "stderr": reason,
        "command": command,
        "hostname": hostname,
        "error": code,
        "protocol": "ssh",
    }


def _pin_host_keys(client: "paramiko.SSHClient") -> Optional[str]:
    """Trust only host keys in the ELONE_SSH_KNOWN_HOSTS file; unknown hosts are rejected.

    Returns a refusal reason, or None when the keys are loaded.
    """
    path = (os.environ.get(KNOWN_HOSTS_ENV) or "").strip()
    if not path:
        return f"{KNOWN_HOSTS_ENV} is not set: refusing SSH without pinned host keys"
    if not os.path.isfile(path):
        return f"{KNOWN_HOSTS_ENV} does not point to a readable known_hosts file"
    try:
        client.load_host_keys(path)
    except (OSError, paramiko.SSHException) as exc:
        return f"Cannot load {KNOWN_HOSTS_ENV}: {type(exc).__name__}"
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    return None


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

    # 3. Fallback to mDNS (.local) for local network laptops
    try:
        mdns_name = f"{hostname.rstrip('.')}.local"
        socket.gethostbyname(mdns_name)
        return mdns_name
    except Exception:
        pass

    return hostname


def run_remote_ssh_command(
    hostname: str,
    command: str,
    shell: str = "powershell",
    username: str = None,
    password: str = None,
    timeout_seconds: int = 90,
    elevated: bool = False,
    port: int = 22,
) -> Dict[str, Any]:
    """Executes a shell command on a target machine over SSH via Paramiko.

    Dynamically handles local machine direct execution or remote SSH execution.
    Never elevates; credentials must be passed in (vault or dev credentials file), with no default.
    """
    if not hostname or not isinstance(hostname, str):
        hostname = "localhost"
    if not command or not isinstance(command, str):
        command = ""

    host_lower = hostname.lower()
    local_comp_name = os.environ.get("COMPUTERNAME", "").lower()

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

    # Local execution fast-path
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
                "protocol": "local",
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
                "protocol": "local",
            }

    # Remote Paramiko SSH execution path
    resolved_target = resolve_remote_target(hostname)
    if not username or not password:
        return {
            "success": False,
            "exit_code": -1,
            "stdout": "",
            "stderr": "No credential available for this host; credentials come only from the vault",
            "command": command,
            "hostname": hostname,
            "error": "CREDENTIAL_MISSING",
            "protocol": "ssh",
        }
    user, pwd = username, password

    client = paramiko.SSHClient()
    refusal = _pin_host_keys(client)
    if refusal is not None:
        client.close()
        return _ssh_refusal(command, hostname, "SSH_KNOWN_HOSTS_MISSING", refusal)

    try:
        client.connect(
            hostname=resolved_target,
            port=port,
            username=user,
            password=pwd,
            timeout=timeout_seconds,
            banner_timeout=timeout_seconds,
        )

        shell = "powershell" if not shell or shell.lower() == "cmd" else shell
        if shell == "powershell":
            escaped_cmd = command.replace('"', '\\"')
            remote_cmd = f'powershell.exe -NoProfile -NonInteractive -Command "{escaped_cmd}"'
        else:
            escaped_cmd = command.replace('"', '""')
            remote_cmd = f'cmd.exe /c "{escaped_cmd}"'

        stdin, stdout_stream, stderr_stream = client.exec_command(remote_cmd, timeout=timeout_seconds)

        exit_code = stdout_stream.channel.recv_exit_status()
        stdout = stdout_stream.read().decode("utf-8", errors="replace").strip()
        stderr = stderr_stream.read().decode("utf-8", errors="replace").strip()

        return {
            "success": exit_code == 0,
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "command": command,
            "hostname": hostname,
            "protocol": "ssh",
        }
    except paramiko.BadHostKeyException:
        return _ssh_refusal(command, hostname, "SSH_HOST_KEY_MISMATCH",
                            "The host's SSH key does not match the pinned key: refusing to connect")
    except paramiko.SSHException as e:
        if "known_hosts" in str(e):
            return _ssh_refusal(command, hostname, "SSH_HOST_KEY_UNKNOWN",
                                f"The host is not in {KNOWN_HOSTS_ENV}: refusing to connect")
        return {
            "success": False,
            "exit_code": -1,
            "stdout": "",
            "stderr": f"[Paramiko SSH Error]: {str(e)}",
            "command": command,
            "hostname": hostname,
            "error": str(e),
            "protocol": "ssh",
        }
    except Exception as e:
        return {
            "success": False,
            "exit_code": -1,
            "stdout": "",
            "stderr": f"[Paramiko SSH Error]: {str(e)}",
            "command": command,
            "hostname": hostname,
            "error": str(e),
            "protocol": "ssh",
        }
    finally:
        client.close()


def _needs_jea_result(command: str, hostname: str, reason: str, exit_code: int = 5) -> Dict[str, Any]:
    """A clear, non-retryable failure for anything that would need local elevation."""
    return {
        "success": False,
        "exit_code": exit_code or 5,
        "stdout": "",
        "stderr": f"Command needs elevated rights: it needs a JEA endpoint with this capability ({reason[:200]})",
        "command": command,
        "hostname": hostname,
        "protocol": "local",
    }
