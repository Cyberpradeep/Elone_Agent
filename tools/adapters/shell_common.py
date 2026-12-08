"""Shared command template rendering, sanitization, and output field extraction for shell_exec."""

import re
from typing import Any, Dict

from contracts.adapters import ShellExecInput
from execution_tools.ast_sandbox import scan_commands_for_ast_threats
from tools.adapters.base import AdapterError

_SHELL_UNSAFE_RE = re.compile(r"[\r\n;&|`]|(?:\$\()")
_TPL_RE = re.compile(r"\{\{\s*(?:entities|variables)\.([A-Za-z0-9_.-]+)\s*\}\}")


def render_and_validate_shell_command(req: ShellExecInput) -> str:
    """Safely render {{entities.*}}/{{variables.*}} placeholders and enforce AST security."""
    params = dict(req.resolved_params)
    if req.target_host and "hostname" not in params:
        params["hostname"] = req.target_host

    def _subst(match: re.Match) -> str:
        key = match.group(1).strip()
        if key not in params or params[key] is None:
            return match.group(0)
        val = str(params[key])
        if _SHELL_UNSAFE_RE.search(val):
            raise AdapterError(
                "UNSAFE_COMMAND_PARAMETER",
                f"Parameter '{key}' contains forbidden shell metacharacters",
            )
        return val

    rendered = _TPL_RE.sub(_subst, req.command_template)
    threats = scan_commands_for_ast_threats([rendered])
    if threats:
        raise AdapterError("SECURITY_SANDBOX_BLOCKED", str(threats[0].get("description")))
    return rendered


def extract_shell_parsed_fields(rendered: str, stdout: str, exit_code: int) -> Dict[str, Any]:
    """Derive deterministic structured status hints from real shell output."""
    low_cmd = rendered.lower()
    low_out = (stdout or "").lower()
    parsed: Dict[str, Any] = {}
    if "test-connection" in low_cmd or low_cmd.startswith("ping "):
        parsed["host_reachable"] = exit_code == 0
    elif "get-service" in low_cmd:
        if "running" in low_out:
            parsed["status"] = "Running"
        elif "stopped" in low_out:
            parsed["status"] = "Stopped"
    elif "restart-service" in low_cmd or "start-service" in low_cmd:
        parsed["service_restarted"] = exit_code == 0
    elif "curl" in low_cmd and stdout.strip().isdigit():
        parsed["http_code"] = int(stdout.strip())
    return parsed
