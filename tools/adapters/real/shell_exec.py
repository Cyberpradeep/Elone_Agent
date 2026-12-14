"""Real allowlisted command execution adapter wrapping execution_tools. Dev only."""

from typing import Any, Callable, Dict, Optional, Tuple

from contracts.adapters import ShellExecInput
from execution_tools.ssh_executor import run_remote_ssh_command
from execution_tools.winrm_executor import run_remote_command
from shared.environment import require_dev
from tools.adapters.base import Adapter, AdapterError, RawReply
from tools.adapters.shell_common import (
    extract_shell_parsed_fields,
    render_and_validate_shell_command,
)
from tools.credentials.broker import CredentialKindEnum, StepCredential
from tools.credentials.dev_file import dev_credentials_for_host
from tools.registry.specs import SHELL_EXEC


def _credentials_for(target_host: str, credential: Optional[Any]) -> Tuple[Optional[str], Optional[str]]:
    """Vault credential from the broker first; in dev only, the local credentials file."""
    if isinstance(credential, StepCredential):
        if credential.kind != CredentialKindEnum.PASSWORD:
            raise AdapterError("CREDENTIAL_KIND_UNSUPPORTED", "shell_exec needs a username and password credential")
        return credential.username, credential.secret.get_secret_value()
    found = dev_credentials_for_host(target_host)
    if found is None:
        return None, None
    username, password = found
    return username, password.get_secret_value()


class RealShellExec(Adapter):
    """Executes allowlisted read-only shell_exec commands via local PowerShell/WinRM/SSH.

    Refused outside ELONE_ENV=dev: running arbitrary-host shell commands from the engine
    process is a development convenience, never a production path.
    """

    dev_only = True  # ToolRegistry.register_adapter refuses it outside dev

    def __init__(
        self,
        *,
        winrm_runner: Optional[Callable[..., Dict[str, Any]]] = None,
        ssh_runner: Optional[Callable[..., Dict[str, Any]]] = None,
        default_timeout_seconds: int = 60,
    ):
        require_dev("RealShellExec (real shell execution)")
        super().__init__(SHELL_EXEC)
        self._winrm_runner = winrm_runner or run_remote_command
        self._ssh_runner = ssh_runner or run_remote_ssh_command
        self.default_timeout_seconds = default_timeout_seconds

    def health_check(self) -> bool:
        return True

    def call(self, operation: str, request: Any, credential: Optional[Any] = None) -> RawReply:
        if operation not in {"run_readonly", "run_mutating"}:
            raise AdapterError("OPERATION_NOT_IMPLEMENTED", f"shell_exec has no handler for '{operation}'")
        if not isinstance(request, ShellExecInput):
            request = ShellExecInput.model_validate(request)

        require_dev("RealShellExec (real shell execution)")
        rendered = render_and_validate_shell_command(request)
        target_host = request.target_host or "localhost"
        try:
            username, password = _credentials_for(target_host, credential)
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError("CREDENTIAL_UNAVAILABLE", f"No usable credential: {type(exc).__name__}") from exc

        runner = self._ssh_runner if request.shell in {"sh", "bash"} else self._winrm_runner
        runner_args: Dict[str, Any] = {
            "hostname": target_host,
            "command": rendered,
            "shell": request.shell,
            "username": username,
            "password": password,
            "timeout_seconds": self.default_timeout_seconds,
        }
        raw_res = runner(**runner_args)

        exit_code = int(raw_res.get("exit_code", -1))
        stdout = str(raw_res.get("stdout") or "")
        stderr = str(raw_res.get("stderr") or "")

        if exit_code == -1 or raw_res.get("error"):
            raise AdapterError(
                "SHELL_TRANSPORT_ERROR",
                (stderr or str(raw_res.get("error") or "Command transport failed"))[:1000],
            )
        if operation == "run_mutating" and exit_code != 0:
            raise AdapterError(
                "COMMAND_EXECUTION_FAILED",
                (stderr or stdout or f"Command exited with code {exit_code}")[:1000],
            )

        parsed = extract_shell_parsed_fields(rendered, stdout, exit_code)
        output = {
            "command": rendered,
            "shell": request.shell,
            "target_host": request.target_host,
            "exit_code": exit_code,
            "stdout": stdout[:16384],
            "stderr": stderr[:4096],
            "mode": "real",
            "parsed_fields": parsed,
        }
        return RawReply(output=output, raw=raw_res)
