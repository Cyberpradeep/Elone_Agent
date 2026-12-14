"""Shared command template rendering, deny-by-default command checks, and output parsing for shell_exec.

shell_exec runs text on a real host, so the check is an allowlist, not a blocklist:
a command runs only if its name is listed in SHELL_COMMAND_ALLOWLIST and the whole
command matches that name's argument pattern. Only read-only diagnostics that the
pilot and KB SOPs use are listed; anything that changes state goes through a typed
adapter (for example winrm_jea.restart_service), never through shell_exec.

A second, independent layer refuses dangerous constructs even if a future allowlist
entry were too loose: chaining and substitution, encoded commands, Invoke-Expression,
downloads and destructive commands.
"""

import re
from typing import Any, Dict, Pattern

from contracts.adapters import ShellExecInput
from tools.adapters.base import AdapterError

# Characters a placeholder value may never contain: they could break out of quoting,
# chain a second command, or expand a variable on the target.
_PARAM_UNSAFE_RE = re.compile(r"[\r\n;&|`<>\"'$%^(){}\[\]*?!]")
_TPL_RE = re.compile(r"\{\{\s*(?:entities|variables)\.([A-Za-z0-9_.-]+)\s*\}\}")

# --- allowlist: the only commands shell_exec will run (matched case-insensitively) ---

_HOST = r"[a-z0-9][a-z0-9.-]{0,252}"
_QHOST = rf'(?:"{_HOST}"|{_HOST})'
_EXE = r"[a-z0-9_.-]{1,128}"
_SVC = r"[a-z0-9_.-]{1,128}"
_IFEO_KEY = r"hklm\\software\\microsoft\\windows nt\\currentversion\\image file execution options"

SHELL_COMMAND_ALLOWLIST: Dict[str, str] = {
    "hostname": r"hostname",
    "ipconfig": r"ipconfig(?: /all)?",
    "nslookup": rf"nslookup {_QHOST}",
    "ping": rf"ping (?:-[nc] [1-9][0-9]? )?{_QHOST}",
    "test-connection": rf"test-connection (?:-computername )?{_QHOST}(?: -count [1-9][0-9]?)?(?: -quiet)?",
    "tracert": rf"tracert (?:-d )?{_QHOST}",
    "tasklist": rf'tasklist(?: /fi "imagename eq {_EXE}")?',
    "reg": rf'reg query "{_IFEO_KEY}\\{_EXE}"(?: /v debugger)?',
    "get-service": rf'get-service(?: -name)? (?:"{_SVC}"|{_SVC})',
    "get-eventlog": r"get-eventlog -logname (?:system|application) -newest [1-9][0-9]{0,2}(?: -entrytype error)?",
    "uptime": r"uptime",
}

_ALLOWLIST_PATTERNS: Dict[str, Pattern[str]] = {
    name: re.compile(pattern, re.IGNORECASE) for name, pattern in SHELL_COMMAND_ALLOWLIST.items()
}

# --- always refused, even if an allowlist entry would match ---

# Chaining, substitution, redirection, cmd escapes and variable expansion.
_CHAINING_RE = re.compile(r"[;|&`<>\r\n^%]|\$\(|\$\{|@\(")
# A word boundary that treats '-' and '.' as part of a name, so hostnames like rd-srv-01
# do not match the 'rd' alias.
_B = r"(?<![a-z0-9_.-])"
_E = r"(?![a-z0-9_.-])"
_DENIED_PATTERNS = [
    (re.compile(rf"{_B}(?:invoke-expression|iex){_E}"), "Invoke-Expression"),
    (re.compile(rf"{_B}(?:invoke-webrequest|iwr|invoke-restmethod|irm|curl|wget|bitsadmin|start-bitstransfer)(?:\.exe)?{_E}"), "download"),
    (re.compile(rf"{_B}certutil(?:\.exe)?{_E}"), "certutil"),
    (re.compile(rf"{_B}(?:remove-item|ri|rm|rmdir|rd|del|erase)(?:\.exe)?{_E}"), "delete"),
    (re.compile(rf"{_B}(?:format|diskpart|bcdedit|takeown|shutdown)(?:\.com|\.exe)?{_E}"), "destructive system command"),
    (re.compile(rf"{_B}cipher(?:\.exe)?\s.*/w"), "cipher /w"),
    (re.compile(rf"{_B}reg(?:\.exe)?\s+(?:delete|add|import|restore|load|unload|copy|save|export){_E}"), "registry change"),
    (re.compile(rf"{_B}net1?(?:\.exe)?\s+(?:user|localgroup|group|share|stop|start){_E}"), "account or service change"),
    (re.compile(rf"{_B}(?:stop-computer|restart-computer|set-executionpolicy|clear-eventlog){_E}"), "destructive cmdlet"),
    (re.compile(rf"{_B}sc(?:\.exe)?\s+(?:delete|stop|config|create){_E}"), "service change"),
    (re.compile(rf"{_B}wmic(?:\.exe)?\s.*{_B}(?:delete|call){_E}"), "wmic change"),
    (re.compile(rf"{_B}icacls(?:\.exe)?\s.*/grant"), "icacls /grant"),
    (re.compile(rf"{_B}wevtutil(?:\.exe)?\s+(?:cl|clear-log){_E}"), "event log clear"),
    (re.compile(rf"{_B}vssadmin(?:\.exe)?\s+delete{_E}"), "shadow copy delete"),
    (re.compile(rf"{_B}(?:powershell|pwsh|cmd)(?:\.exe)?{_E}"), "nested shell"),
]


def _normalize(command: str) -> str:
    """Lower-case, strip quoting tricks (quotes, carets, backticks) and collapse whitespace."""
    lowered = command.lower()
    stripped = re.sub(r"[\"'^`]", "", lowered)
    return re.sub(r"\s+", " ", stripped).strip()


def _is_encoded_command_switch(token: str) -> bool:
    """PowerShell accepts any prefix of -EncodedCommand (-e, -ec, -enc, ...)."""
    if not token or token[0] not in "-/":
        return False
    name = token.lstrip("-/")
    return name in {"e", "ec"} or (len(name) >= 2 and "encodedcommand".startswith(name))


def check_shell_command_or_raise(rendered: str) -> None:
    """Refuse dangerous constructs, then refuse anything not on the allowlist."""
    if _CHAINING_RE.search(rendered):
        raise AdapterError("SHELL_COMMAND_DENIED", "Command chaining, substitution or redirection is not allowed")
    normalized = _normalize(rendered)
    if any(_is_encoded_command_switch(token) for token in normalized.split(" ")):
        raise AdapterError("SHELL_COMMAND_DENIED", "Encoded commands are not allowed")
    for pattern, label in _DENIED_PATTERNS:
        if pattern.search(normalized):
            raise AdapterError("SHELL_COMMAND_DENIED", f"Command refused: {label}")

    collapsed = re.sub(r"\s+", " ", rendered).strip()
    name = collapsed.split(" ", 1)[0].lower() if collapsed else ""
    pattern = _ALLOWLIST_PATTERNS.get(name)
    if pattern is None or not pattern.fullmatch(collapsed):
        raise AdapterError(
            "SHELL_COMMAND_NOT_ALLOWLISTED",
            f"Command '{name or '<empty>'}' with these arguments is not on the shell_exec allowlist",
        )


def render_and_validate_shell_command(req: ShellExecInput) -> str:
    """Render {{entities.*}}/{{variables.*}} placeholders safely, then apply the deny-by-default check."""
    params = dict(req.resolved_params)
    if req.target_host and "hostname" not in params:
        params["hostname"] = req.target_host

    def _subst(match: re.Match) -> str:
        key = match.group(1).strip()
        if key not in params or params[key] is None:
            return match.group(0)
        val = str(params[key])
        if _PARAM_UNSAFE_RE.search(val):
            raise AdapterError(
                "UNSAFE_COMMAND_PARAMETER",
                f"Parameter '{key}' contains forbidden shell metacharacters",
            )
        return val

    rendered = _TPL_RE.sub(_subst, req.command_template)
    check_shell_command_or_raise(rendered)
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
