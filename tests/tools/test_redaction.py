"""Tests for adapter secret redaction."""

from contracts.execution import REDACTED, find_unredacted_secrets
from contracts.tools import DEFAULT_REDACT_FIELDS
from tools.adapters.redaction import redact_payload, redact_text


def test_secret_keys_are_redacted_recursively():
    data = {
        "user": "svc_ops",
        "Password": "Hunter2!",
        "conn": {"api_key": "abc", "host": "PRN-SRV-01"},
        "items": [{"access_token": "t"}],
    }
    out = redact_payload(data, DEFAULT_REDACT_FIELDS)
    assert out["Password"] == REDACTED
    assert out["conn"] == {"api_key": REDACTED, "host": "PRN-SRV-01"}
    assert out["items"][0]["access_token"] == REDACTED
    assert out["user"] == "svc_ops"
    assert find_unredacted_secrets(out) == []


def test_redaction_does_not_modify_input():
    data = {"password": "x"}
    redact_payload(data, DEFAULT_REDACT_FIELDS)
    assert data == {"password": "x"}


def test_none_secret_values_stay_none():
    assert redact_payload({"token": None}, DEFAULT_REDACT_FIELDS) == {"token": None}


def test_secrets_inside_text_are_redacted():
    text = "login password=Hunter2! then api_key: sk-123 Bearer eyJhbGciOiJIUzI1NiJ9.x key AKIAABCDEFGHIJKLMNOP"
    out = redact_text(text)
    assert "Hunter2!" not in out
    assert "sk-123" not in out
    assert "eyJhbGciOiJIUzI1NiJ9" not in out
    assert "AKIAABCDEFGHIJKLMNOP" not in out
    assert "password=" + REDACTED in out


def test_plain_text_is_unchanged():
    assert redact_text("Spooler restarted on PRN-SRV-01") == "Spooler restarted on PRN-SRV-01"


def test_tool_specific_redact_fields_apply():
    out = redact_payload({"license_code": "ABC-123"}, ["license_code"])
    assert out["license_code"] == REDACTED
