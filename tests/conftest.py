import os
import subprocess
import urllib.request
from urllib.parse import urlsplit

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


# HTTP from tests may only go to the in-process test server or this machine.
_TEST_HTTP_HOSTS = {"testserver", "localhost", "127.0.0.1", "::1"}


def _check_test_host(url) -> None:
    host = (urlsplit(str(url)).hostname or "").lower()
    if host not in _TEST_HTTP_HOSTS:
        raise RuntimeError(f"Test tried to open a real network connection to '{host or url}'")


def _guard_requests_send(real_send):
    def _send(self, request, **kw):
        _check_test_host(request.url)
        return real_send(self, request, **kw)
    return _send


def _guard_urlopen(real_urlopen):
    def _urlopen(url, *a, **kw):
        _check_test_host(url.full_url if isinstance(url, urllib.request.Request) else url)
        return real_urlopen(url, *a, **kw)
    return _urlopen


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
    if os.environ.get("ELONE_TESTLAB_LIVE") != "1":  # Opt-in live smoke tests may reach the test lab
        import requests
        monkeypatch.setattr(requests.Session, "send", _guard_requests_send(requests.Session.send))
        monkeypatch.setattr(urllib.request, "urlopen", _guard_urlopen(urllib.request.urlopen))
