"""Tests for the real ServiceNow adapter against a mocked HTTP transport (no network)."""

import json

import httpx
import pytest

from contracts.execution import InvocationOutcomeEnum
from tools.adapters.base import invoke_adapter
from tools.adapters.real.config import ServiceNowConfig
from tools.adapters.real.servicenow import ServiceNowAdapter
from tools.credentials import CredentialBinding, CredentialBroker, CredentialKindEnum, InMemorySecretSource

INSTANCE = "https://dev00000.service-now.com"
SYS_ID = "a" * 32
RECORD = {
    "sys_id": SYS_ID,
    "number": "INC0010001",
    "state": "In Progress",
    "short_description": "Print spooler stopped on PRN-SRV-01",
    "assignment_group": "Service Desk",
}


class FakeServiceNow:
    def __init__(self):
        self.requests = []
        self.status_override = None
        self.raise_error = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.raise_error:
            raise self.raise_error
        if self.status_override:
            return httpx.Response(self.status_override, json={"error": {"message": "x"}})
        if request.method == "GET" and request.url.path == "/api/now/table/incident":
            query = request.url.params.get("sysparm_query")
            return httpx.Response(200, json={"result": [RECORD] if query == "number=INC0010001" else []})
        if request.method == "PATCH" and request.url.path == f"/api/now/table/incident/{SYS_ID}":
            return httpx.Response(200, json={"result": {"sys_id": SYS_ID, "number": "INC0010001", "sys_mod_count": "7"}})
        return httpx.Response(404, json={"error": {}})


@pytest.fixture
def fake():
    return FakeServiceNow()


def _adapter(fake):
    config = ServiceNowConfig(instance_url=INSTANCE, credential_path="kv/snow")
    return ServiceNowAdapter(config, transport=httpx.MockTransport(fake.handler))


def _broker(kind=CredentialKindEnum.PASSWORD):
    secrets = {"kv/snow": {"username": "elone.integration", "password": "Sn0w!", "token": "tok-abc"}}
    key = "token" if kind == CredentialKindEnum.TOKEN else "password"
    return CredentialBroker(
        InMemorySecretSource(secrets),
        [CredentialBinding(tool_name="servicenow", path="kv/snow", kind=kind, secret_key=key)],
    )


def _invoke(fake, operation, params, kind=CredentialKindEnum.PASSWORD):
    broker = _broker(kind)
    with broker.step_credential("servicenow", operation, "INC-2041", 1) as cred:
        return invoke_adapter(_adapter(fake), operation, params, credential=cred)


def test_get_incident_uses_narrow_query_and_basic_auth(fake):
    res = _invoke(fake, "get_incident", {"incident_number": "INC0010001"})
    assert res.outcome == InvocationOutcomeEnum.SUCCESS
    assert res.output == {
        "incident_number": "INC0010001",
        "state": "In Progress",
        "short_description": "Print spooler stopped on PRN-SRV-01",
        "assignment_group": "Service Desk",
    }
    (req,) = fake.requests
    assert str(req.url).startswith(INSTANCE + "/api/now/table/incident")
    assert req.url.params["sysparm_limit"] == "1"
    assert req.url.params["sysparm_fields"] == "sys_id,number,state,short_description,assignment_group"
    assert req.headers["Authorization"].startswith("Basic ")


def test_token_credential_uses_bearer(fake):
    _invoke(fake, "get_incident", {"incident_number": "INC0010001"}, kind=CredentialKindEnum.TOKEN)
    assert fake.requests[0].headers["Authorization"] == "Bearer tok-abc"


def test_unknown_incident(fake):
    res = _invoke(fake, "get_incident", {"incident_number": "INC0099999"})
    assert (res.outcome, res.error_code) == (InvocationOutcomeEnum.FAILED, "INCIDENT_NOT_FOUND")


def test_query_injection_is_blocked_by_input_schema(fake):
    res = _invoke(fake, "get_incident", {"incident_number": "INC0010001^ORactive=true"})
    assert (res.outcome, res.error_code) == (InvocationOutcomeEnum.REJECTED, "INPUT_INVALID")
    assert fake.requests == []


def test_add_work_note_finds_then_patches(fake):
    res = _invoke(fake, "add_work_note", {"incident_number": "INC0010001", "note": "Engine restarted Spooler"})
    assert res.outcome == InvocationOutcomeEnum.SUCCESS
    assert res.output == {"incident_number": "INC0010001", "note_id": f"{SYS_ID}-7"}
    get, patch = fake.requests
    assert get.method == "GET" and patch.method == "PATCH"
    assert json.loads(patch.content) == {"work_notes": "Engine restarted Spooler"}


@pytest.mark.parametrize(
    "status,code",
    [(401, "AUTH_FAILED"), (403, "ACCESS_DENIED"), (429, "RATE_LIMITED"), (500, "SERVICENOW_UNAVAILABLE"),
     (400, "SERVICENOW_ERROR"), (302, "SERVICENOW_ERROR")],
)
def test_http_errors_map_to_codes(fake, status, code):
    fake.status_override = status
    res = _invoke(fake, "get_incident", {"incident_number": "INC0010001"})
    assert (res.outcome, res.error_code) == (InvocationOutcomeEnum.FAILED, code)


def test_timeout_during_update_is_unknown_outcome(fake):
    fake.raise_error = httpx.ReadTimeout("slow")
    res = _invoke(fake, "add_work_note", {"incident_number": "INC0010001", "note": "x"})
    assert (res.outcome, res.error_code) == (InvocationOutcomeEnum.TIMEOUT_UNKNOWN, "UPSTREAM_TIMEOUT")


def test_connection_failure(fake):
    fake.raise_error = httpx.ConnectError("refused")
    res = _invoke(fake, "get_incident", {"incident_number": "INC0010001"})
    assert res.error_code == "SERVICENOW_UNREACHABLE"


def test_password_never_in_result(fake):
    res = _invoke(fake, "get_incident", {"incident_number": "INC0010001"})
    assert "Sn0w!" not in res.model_dump_json()


def test_refuses_without_credential(fake):
    res = invoke_adapter(_adapter(fake), "get_incident", {"incident_number": "INC0010001"})
    assert res.error_code == "CREDENTIAL_MISSING"
    assert fake.requests == []
