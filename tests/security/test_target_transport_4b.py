"""Step 4b: SSH host keys are pinned (RejectPolicy + known_hosts); WinRM uses HTTPS 5986 with validation.

Fakes only: no real SSH or WinRM connection is opened.
"""

import paramiko
import pytest

import execution_tools.ssh_executor as ssh_executor
import execution_tools.winrm_executor as winrm_executor

REMOTE = "remote-host.example.test"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ELONE_ENV", "dev")
    for name in ("ELONE_SSH_KNOWN_HOSTS", "ELONE_WINRM_CA_BUNDLE", "ELONE_DEV_ALLOW_INSECURE_WINRM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(ssh_executor, "resolve_remote_target", lambda h: h)
    monkeypatch.setattr(winrm_executor, "resolve_remote_target", lambda h: h)


# --- SSH --------------------------------------------------------------------------------


class _FakeChannel:
    @staticmethod
    def recv_exit_status():
        return 0


class _FakeStream:
    channel = _FakeChannel()

    def __init__(self, data: bytes):
        self._data = data

    def read(self):
        return self._data


class FakeSSHClient:
    """Mimics paramiko: a host not in the loaded known_hosts hits the missing-key policy."""

    instances = []
    known = {}
    presented_key_matches = True

    def __init__(self):
        self.policy = None
        self.loaded = []
        self.closed = False
        FakeSSHClient.instances.append(self)

    def set_missing_host_key_policy(self, policy):
        self.policy = policy

    def load_host_keys(self, path):
        self.loaded.append(path)

    def connect(self, hostname, **kw):
        if hostname not in self.known:
            if isinstance(self.policy, paramiko.AutoAddPolicy):
                return  # The old, unsafe behaviour: trust on first use
            raise paramiko.SSHException(f"Server '{hostname}' not found in known_hosts")
        if not self.presented_key_matches:
            raise paramiko.BadHostKeyException(hostname, paramiko.RSAKey.generate(1024), paramiko.RSAKey.generate(1024))

    def exec_command(self, cmd, timeout=None):
        return None, _FakeStream(b"ok"), _FakeStream(b"")

    def close(self):
        self.closed = True


@pytest.fixture
def fake_ssh(monkeypatch, tmp_path):
    FakeSSHClient.instances = []
    FakeSSHClient.known = {}
    FakeSSHClient.presented_key_matches = True
    monkeypatch.setattr(ssh_executor.paramiko, "SSHClient", FakeSSHClient)
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text("# pinned keys\n", encoding="utf-8")
    return known_hosts


def _ssh(**kw):
    return ssh_executor.run_remote_ssh_command(REMOTE, "hostname", username="svc", password="pw", **kw)


def test_ssh_refuses_without_known_hosts_setting(fake_ssh):
    res = _ssh()
    assert res["success"] is False and res["error"] == "SSH_KNOWN_HOSTS_MISSING"
    assert "ELONE_SSH_KNOWN_HOSTS" in res["stderr"]
    assert FakeSSHClient.instances[0].closed is True


def test_ssh_refuses_when_known_hosts_file_missing(fake_ssh, monkeypatch, tmp_path):
    monkeypatch.setenv("ELONE_SSH_KNOWN_HOSTS", str(tmp_path / "absent"))
    assert _ssh()["error"] == "SSH_KNOWN_HOSTS_MISSING"


def test_ssh_refuses_unreadable_known_hosts(fake_ssh, monkeypatch):
    monkeypatch.setenv("ELONE_SSH_KNOWN_HOSTS", str(fake_ssh))

    def broken(self, path):
        raise OSError("permission denied")

    monkeypatch.setattr(FakeSSHClient, "load_host_keys", broken)
    res = _ssh()
    assert res["error"] == "SSH_KNOWN_HOSTS_MISSING" and "OSError" in res["stderr"]


def test_ssh_unknown_host_key_is_refused_with_reject_policy(fake_ssh, monkeypatch):
    monkeypatch.setenv("ELONE_SSH_KNOWN_HOSTS", str(fake_ssh))
    res = _ssh()
    client = FakeSSHClient.instances[0]
    assert isinstance(client.policy, paramiko.RejectPolicy)
    assert client.loaded == [str(fake_ssh)]
    assert res["success"] is False and res["error"] == "SSH_HOST_KEY_UNKNOWN"


def test_ssh_changed_host_key_is_refused(fake_ssh, monkeypatch):
    monkeypatch.setenv("ELONE_SSH_KNOWN_HOSTS", str(fake_ssh))
    FakeSSHClient.known = {REMOTE: "key"}
    FakeSSHClient.presented_key_matches = False
    assert _ssh()["error"] == "SSH_HOST_KEY_MISMATCH"


def test_ssh_known_host_runs(fake_ssh, monkeypatch):
    monkeypatch.setenv("ELONE_SSH_KNOWN_HOSTS", str(fake_ssh))
    FakeSSHClient.known = {REMOTE: "key"}
    res = _ssh()
    assert res["success"] is True and res["stdout"] == "ok" and res["protocol"] == "ssh"


def test_ssh_other_ssh_errors_are_reported_as_failures(fake_ssh, monkeypatch):
    monkeypatch.setenv("ELONE_SSH_KNOWN_HOSTS", str(fake_ssh))
    FakeSSHClient.known = {REMOTE: "key"}

    def auth_fail(self, hostname, **kw):
        raise paramiko.AuthenticationException("auth failed")

    monkeypatch.setattr(FakeSSHClient, "connect", auth_fail)
    res = _ssh()
    assert res["success"] is False and "auth failed" in res["error"]


def test_ssh_executor_no_longer_uses_autoaddpolicy():
    import inspect

    assert "AutoAddPolicy" not in inspect.getsource(ssh_executor)


# --- WinRM -------------------------------------------------------------------------------


class FakeSession:
    calls = []

    def __init__(self, target, auth, **kw):
        FakeSession.calls.append({"target": target, **kw})

    def run_ps(self, script):
        class _R:
            status_code = 0
            std_out = b"ok"
            std_err = b""
        return _R()


@pytest.fixture
def fake_winrm(monkeypatch):
    FakeSession.calls = []
    monkeypatch.setattr(winrm_executor.winrm, "Session", FakeSession)
    return FakeSession


def _winrm():
    return winrm_executor.run_remote_command(REMOTE, "hostname", username="svc", password="pw")


def test_winrm_uses_https_5986_with_certificate_validation(fake_winrm):
    res = _winrm()
    call = fake_winrm.calls[0]
    assert res["success"] is True
    assert call["target"] == f"https://{REMOTE}:5986/wsman"
    assert call["server_cert_validation"] == "validate"
    assert "ca_trust_path" not in call


def test_winrm_uses_the_configured_ca_bundle(fake_winrm, monkeypatch, tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    monkeypatch.setenv("ELONE_WINRM_CA_BUNDLE", str(ca))
    _winrm()
    assert fake_winrm.calls[0]["ca_trust_path"] == str(ca)


def test_winrm_refuses_a_missing_ca_bundle(fake_winrm, monkeypatch, tmp_path):
    monkeypatch.setenv("ELONE_WINRM_CA_BUNDLE", str(tmp_path / "absent.pem"))
    res = _winrm()
    assert res["error"] == "WINRM_TRANSPORT_REFUSED" and not fake_winrm.calls


def test_winrm_insecure_http_allowed_only_in_dev_with_flag(fake_winrm, monkeypatch):
    monkeypatch.setenv("ELONE_DEV_ALLOW_INSECURE_WINRM", "true")
    _winrm()
    call = fake_winrm.calls[0]
    assert call["target"] == f"http://{REMOTE}:5985/wsman" and call["server_cert_validation"] == "ignore"


@pytest.mark.parametrize("env", ["uat", "prod"])
def test_winrm_insecure_flag_refused_in_uat_prod(fake_winrm, monkeypatch, env):
    monkeypatch.setenv("ELONE_ENV", env)
    monkeypatch.setenv("ELONE_DEV_ALLOW_INSECURE_WINRM", "true")
    res = _winrm()
    assert res["success"] is False and res["error"] == "WINRM_TRANSPORT_REFUSED"
    assert not fake_winrm.calls


@pytest.mark.parametrize("env", ["uat", "prod"])
def test_winrm_https_with_validation_in_uat_prod(fake_winrm, monkeypatch, env):
    monkeypatch.setenv("ELONE_ENV", env)
    _winrm()
    assert fake_winrm.calls[0]["target"].startswith("https://")
    assert fake_winrm.calls[0]["server_cert_validation"] == "validate"


def test_winrm_flag_other_than_true_keeps_https(fake_winrm, monkeypatch):
    monkeypatch.setenv("ELONE_DEV_ALLOW_INSECURE_WINRM", "yes")
    _winrm()
    assert fake_winrm.calls[0]["target"].startswith("https://")
