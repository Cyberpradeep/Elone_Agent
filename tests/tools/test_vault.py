"""Tests for secret sources: in-memory and HashiCorp Vault (mocked HTTP)."""

import json

import httpx
import pytest
from pydantic import SecretStr

from tools.credentials.vault import (
    HashiCorpVaultSource,
    InMemorySecretSource,
    SecretSourceError,
    validate_secret_path,
)

VAULT = "https://vault.lab.test"


# --- path validation and in-memory source ---


@pytest.mark.parametrize("bad", ["", "../etc/passwd", "a//b", "/leading", "trailing/", "sp ace/x", "a/b?x=1"])
def test_bad_secret_paths_rejected(bad):
    with pytest.raises(SecretSourceError) as e:
        validate_secret_path(bad)
    assert e.value.code == "INVALID_SECRET_PATH"


def test_in_memory_source_reads_and_hides_values():
    source = InMemorySecretSource({"kv/winrm": {"username": "svc", "password": "P@ss"}})
    record = source.read("kv/winrm")
    assert record.data["password"].get_secret_value() == "P@ss"
    assert "P@ss" not in repr(record)


def test_in_memory_source_missing_and_unavailable():
    source = InMemorySecretSource({})
    with pytest.raises(SecretSourceError, match="SECRET_NOT_FOUND"):
        source.read("kv/missing")
    source.available = False
    with pytest.raises(SecretSourceError, match="VAULT_UNAVAILABLE"):
        source.read("kv/missing")


def test_in_memory_leases_are_issued_and_revocable():
    source = InMemorySecretSource({"ad/creds/jea": {"username": "u", "password": "p"}}, lease_seconds=120)
    record = source.read("ad/creds/jea")
    assert record.lease_seconds == 120 and record.lease_id
    source.revoke_lease(record.lease_id)
    assert source.revoked_leases == [record.lease_id]


# --- HashiCorp Vault over mocked HTTP ---


class FakeVault:
    """Minimal Vault HTTP behaviour for AppRole login, KV v2, dynamic secrets and lease revocation."""

    def __init__(self):
        self.logins = 0
        self.requests = []
        self.token_ttl = 600
        self.deny_reads = False
        self.down = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused")
        self.requests.append(request)
        path = request.url.path
        if path == "/v1/auth/approle/login":
            body = json.loads(request.content)
            if body != {"role_id": "role-1", "secret_id": "secret-1"}:
                return httpx.Response(400, json={"errors": ["invalid"]})
            self.logins += 1
            return httpx.Response(200, json={"auth": {"client_token": f"tok-{self.logins}", "lease_duration": self.token_ttl}})
        if request.headers.get("X-Vault-Token") != f"tok-{self.logins}":
            return httpx.Response(403, json={"errors": ["permission denied"]})
        if path == "/v1/kv/data/elone/winrm":
            if self.deny_reads:
                return httpx.Response(403, json={"errors": ["permission denied"]})
            return httpx.Response(200, json={"data": {"data": {"username": "svc", "password": "P@ss"},
                                                      "metadata": {"version": 3}}, "lease_duration": 0})
        if path == "/v1/ad/creds/jea":
            return httpx.Response(200, json={"data": {"username": "svc_dyn", "current_password": "Dyn!"},
                                             "lease_id": "ad/creds/jea/abc", "lease_duration": 120})
        if path == "/v1/sys/leases/revoke" and request.method == "PUT":
            return httpx.Response(204)
        if path == "/v1/kv/data/elone/empty":
            return httpx.Response(200, json={"data": {"data": {}, "metadata": {}}})
        if path == "/v1/kv/data/elone/broken":
            return httpx.Response(500, json={"errors": ["boom"]})
        return httpx.Response(404, json={"errors": []})


@pytest.fixture
def fake():
    return FakeVault()


def _source(fake, clock=None, **kwargs):
    return HashiCorpVaultSource(
        address=VAULT,
        role_id="role-1",
        secret_id=SecretStr("secret-1"),
        transport=httpx.MockTransport(fake.handler),
        clock=clock or (lambda: 0.0),
        **kwargs,
    )


def test_vault_requires_https():
    with pytest.raises(SecretSourceError, match="INSECURE_VAULT_ADDRESS"):
        HashiCorpVaultSource(address="http://vault", role_id="r", secret_id=SecretStr("s"))


def test_kv_v2_secret_read_after_approle_login(fake):
    record = _source(fake).read("kv/data/elone/winrm")
    assert record.data["username"].get_secret_value() == "svc"
    assert record.data["password"].get_secret_value() == "P@ss"
    assert record.lease_seconds is None
    assert fake.logins == 1


def test_token_is_reused_until_near_expiry_then_renewed(fake):
    now = [0.0]
    source = _source(fake, clock=lambda: now[0])
    source.read("kv/data/elone/winrm")
    source.read("kv/data/elone/winrm")
    assert fake.logins == 1
    now[0] = 600 - 10  # Inside the renewal margin
    source.read("kv/data/elone/winrm")
    assert fake.logins == 2


def test_dynamic_secret_carries_lease_and_can_be_revoked(fake):
    source = _source(fake)
    record = source.read("ad/creds/jea")
    assert record.lease_id == "ad/creds/jea/abc"
    assert record.lease_seconds == 120
    source.revoke_lease(record.lease_id)
    revoke = fake.requests[-1]
    assert revoke.method == "PUT" and json.loads(revoke.content) == {"lease_id": "ad/creds/jea/abc"}


def test_namespace_header_is_sent(fake):
    _source(fake, namespace="elone").read("kv/data/elone/winrm")
    assert all(r.headers.get("X-Vault-Namespace") == "elone" for r in fake.requests)


@pytest.mark.parametrize(
    "path,code",
    [
        ("kv/data/elone/missing", "SECRET_NOT_FOUND"),
        ("kv/data/elone/empty", "SECRET_NOT_FOUND"),
        ("kv/data/elone/broken", "VAULT_ERROR"),
    ],
)
def test_vault_errors_map_to_codes(fake, path, code):
    with pytest.raises(SecretSourceError) as e:
        _source(fake).read(path)
    assert e.value.code == code


def test_access_denied_clears_token_so_next_call_logs_in_again(fake):
    source = _source(fake)
    fake.deny_reads = True
    with pytest.raises(SecretSourceError, match="VAULT_ACCESS_DENIED"):
        source.read("kv/data/elone/winrm")
    fake.deny_reads = False
    source.read("kv/data/elone/winrm")
    assert fake.logins == 2


def test_vault_unreachable_fails_closed(fake):
    fake.down = True
    with pytest.raises(SecretSourceError, match="VAULT_UNAVAILABLE"):
        _source(fake).read("kv/data/elone/winrm")


def test_bad_login_fails(fake):
    source = HashiCorpVaultSource(
        address=VAULT, role_id="role-1", secret_id=SecretStr("wrong"), transport=httpx.MockTransport(fake.handler)
    )
    with pytest.raises(SecretSourceError, match="VAULT_ERROR"):
        source.read("kv/data/elone/winrm")


def test_secret_id_never_in_repr(fake):
    assert "secret-1" not in repr(_source(fake).__dict__)
