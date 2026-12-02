"""Tests for per-step short-lived credentials and their use by the adapter framework."""

from datetime import datetime, timedelta

import pytest

from contracts.execution import InvocationOutcomeEnum
from tools.adapters.base import invoke_adapter
from tools.adapters.mock import MockWinRMJEA
from tools.credentials import (
    CredentialBinding,
    CredentialBroker,
    CredentialError,
    CredentialKindEnum,
    InMemorySecretSource,
)

T0 = datetime(2026, 11, 24, 9, 0, 0)
SECRETS = {
    "kv/winrm": {"username": "svc_jea", "password": "P@ss"},
    "kv/snow": {"token": "tok-123"},
    "kv/incomplete": {"username": "svc_jea"},
}


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


def _broker(clock, source=None, max_ttl=300):
    return CredentialBroker(
        source or InMemorySecretSource(SECRETS),
        [
            CredentialBinding(tool_name="winrm_jea", path="kv/winrm", kind=CredentialKindEnum.PASSWORD),
            CredentialBinding(tool_name="servicenow", path="kv/snow", kind=CredentialKindEnum.TOKEN, secret_key="token"),
            CredentialBinding(tool_name="monitoring", path="kv/incomplete", kind=CredentialKindEnum.PASSWORD),
        ],
        max_ttl_seconds=max_ttl,
        clock=clock,
    )


def test_issued_credential_is_bound_to_one_step(clock):
    cred = _broker(clock).issue("winrm_jea", "restart_service", "INC-2041", 2)
    assert (cred.tool_name, cred.operation, cred.issue_id, cred.step_number) == (
        "winrm_jea", "restart_service", "INC-2041", 2)
    assert cred.username == "svc_jea"
    assert cred.secret.get_secret_value() == "P@ss"
    assert cred.expires_at == T0 + timedelta(seconds=300)


def test_secret_never_appears_in_repr_or_audit_view(clock):
    cred = _broker(clock).issue("winrm_jea", "get_service", "INC-2041", 1)
    assert "P@ss" not in repr(cred)
    assert "P@ss" not in str(cred.audit_view())
    assert "secret" not in cred.audit_view()


def test_token_credential(clock):
    cred = _broker(clock).issue("servicenow", "add_work_note", "INC-2041", 3)
    assert cred.kind == CredentialKindEnum.TOKEN
    assert cred.secret.get_secret_value() == "tok-123"


def test_ttl_is_capped_by_shorter_vault_lease(clock):
    source = InMemorySecretSource(SECRETS, lease_seconds=60)
    cred = _broker(clock, source=source).issue("winrm_jea", "get_service", "INC-2041", 1)
    assert cred.expires_at == T0 + timedelta(seconds=60)


@pytest.mark.parametrize("ttl", [0, 901])
def test_max_ttl_bounds(clock, ttl):
    with pytest.raises(ValueError):
        _broker(clock, max_ttl=ttl)


def test_unknown_tool_has_no_binding(clock):
    with pytest.raises(CredentialError) as e:
        _broker(clock).issue("pagerduty", "trigger_page", "INC-2043", 4)
    assert e.value.code == "NO_CREDENTIAL_BINDING"


def test_vault_down_fails_closed(clock):
    source = InMemorySecretSource(SECRETS)
    source.available = False
    with pytest.raises(CredentialError) as e:
        _broker(clock, source=source).issue("winrm_jea", "get_service", "INC-2041", 1)
    assert e.value.code == "VAULT_UNAVAILABLE"


def test_incomplete_secret_rejected(clock):
    with pytest.raises(CredentialError) as e:
        _broker(clock).issue("monitoring", "check_sql", "INC-2043", 1)
    assert e.value.code == "SECRET_INCOMPLETE"


def test_check_for_wrong_operation(clock):
    cred = _broker(clock).issue("winrm_jea", "get_service", "INC-2041", 1)
    with pytest.raises(CredentialError) as e:
        cred.check_for("winrm_jea", "restart_service", now=T0)
    assert e.value.code == "CREDENTIAL_SCOPE_MISMATCH"


def test_check_for_expired(clock):
    cred = _broker(clock).issue("winrm_jea", "get_service", "INC-2041", 1)
    with pytest.raises(CredentialError) as e:
        cred.check_for("winrm_jea", "get_service", now=T0 + timedelta(seconds=301))
    assert e.value.code == "CREDENTIAL_EXPIRED"


def test_revoked_credential_refused_and_lease_revoked(clock):
    source = InMemorySecretSource(SECRETS, lease_seconds=120)
    broker = _broker(clock, source=source)
    cred = broker.issue("winrm_jea", "get_service", "INC-2041", 1)
    broker.revoke(cred)
    broker.revoke(cred)  # Safe twice
    assert broker.active_count == 0
    assert source.revoked_leases.count(cred.lease_id) == 2
    with pytest.raises(CredentialError) as e:
        cred.check_for("winrm_jea", "get_service", now=T0)
    assert e.value.code == "CREDENTIAL_REVOKED"


def test_step_credential_context_always_revokes(clock):
    broker = _broker(clock)
    with pytest.raises(RuntimeError):
        with broker.step_credential("winrm_jea", "get_service", "INC-2041", 1) as cred:
            assert broker.active_count == 1
            raise RuntimeError("step crashed")
    assert cred.revoked and broker.active_count == 0


def test_revoke_all_for_kill_switch(clock):
    broker = _broker(clock)
    creds = [broker.issue("winrm_jea", "get_service", "INC-2041", n) for n in (1, 2, 3)]
    assert broker.revoke_all() == 3
    assert all(c.revoked for c in creds)


# --- framework enforcement ---


class _RealishWinRM(MockWinRMJEA):
    requires_credential = True


GET = {"name": "Spooler", "target_host": "PRN-SRV-01"}


def test_adapter_needing_credential_is_refused_without_one():
    res = invoke_adapter(_RealishWinRM(), "get_service", GET)
    assert (res.outcome, res.error_code) == (InvocationOutcomeEnum.REJECTED, "CREDENTIAL_MISSING")


def test_valid_credential_lets_call_through():
    broker = CredentialBroker(InMemorySecretSource(SECRETS),
                              [CredentialBinding(tool_name="winrm_jea", path="kv/winrm", kind="PASSWORD")])
    with broker.step_credential("winrm_jea", "get_service", "INC-2041", 1) as cred:
        res = invoke_adapter(_RealishWinRM(), "get_service", GET, credential=cred)
    assert res.outcome == InvocationOutcomeEnum.SUCCESS


@pytest.mark.parametrize("problem,code", [("revoked", "CREDENTIAL_REVOKED"), ("other_op", "CREDENTIAL_SCOPE_MISMATCH")])
def test_bad_credential_is_refused_before_calling(problem, code):
    broker = CredentialBroker(InMemorySecretSource(SECRETS),
                              [CredentialBinding(tool_name="winrm_jea", path="kv/winrm", kind="PASSWORD")])
    op = "restart_service" if problem == "other_op" else "get_service"
    cred = broker.issue("winrm_jea", op, "INC-2041", 1)
    if problem == "revoked":
        broker.revoke(cred)
    adapter = _RealishWinRM()
    res = invoke_adapter(adapter, "get_service", GET, credential=cred)
    assert (res.outcome, res.error_code) == (InvocationOutcomeEnum.REJECTED, code)
    assert adapter.calls == []
