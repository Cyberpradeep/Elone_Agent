import os
import subprocess

import pytest
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(BASE_DIR, ".env"))

# Tests must never run real commands on the developer's machine or reach real hosts.
_FORBIDDEN_PROGRAMS = {"powershell", "pwsh", "cmd", "ssh", "winrs"}
_RealPopen = subprocess.Popen


def _program_name(args) -> str:
    first = args if isinstance(args, (str, bytes, os.PathLike)) else (args[0] if args else "")
    text = os.fsdecode(first).strip().strip('"')
    if isinstance(args, (str, bytes)):
        text = text.split()[0] if text.split() else ""
    name = os.path.basename(text).lower()
    return name[:-4] if name.endswith(".exe") else name


class _GuardedPopen(_RealPopen):
    def __init__(self, args, *a, **kw):
        if _program_name(args) in _FORBIDDEN_PROGRAMS:
            raise RuntimeError(f"Test tried to start a real shell or remote session: {_program_name(args)}")
        super().__init__(args, *a, **kw)


def _refuse_remote(*_a, **_kw):
    raise RuntimeError("Test tried to open a real WinRM or SSH session")


@pytest.fixture(autouse=True)
def _no_real_shell_or_remote_sessions(monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", _GuardedPopen)
    try:
        import winrm
        monkeypatch.setattr(winrm, "Session", _refuse_remote)
    except ImportError:
        pass
    try:
        import paramiko
        monkeypatch.setattr(paramiko.SSHClient, "connect", _refuse_remote)
    except ImportError:
        pass
