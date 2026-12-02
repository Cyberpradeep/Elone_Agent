"""Live read-only smoke tests against the real test lab.

Skipped unless ELONE_TESTLAB_LIVE=1 and the test-lab settings (see
tools/adapters/real/config.py) are present. These tests only READ: they never
restart services, flush caches or write ServiceNow notes.

Extra settings:
  TESTLAB_SMOKE_HOST      an allowlisted host
  TESTLAB_SMOKE_SERVICE   a service the JEA role lets Get-Service read
  TESTLAB_SMOKE_INCIDENT  an incident number on the ServiceNow dev instance
"""

import os

import pytest

from contracts.execution import InvocationOutcomeEnum

pytestmark = pytest.mark.skipif(os.getenv("ELONE_TESTLAB_LIVE") != "1", reason="Live test lab not enabled")


@pytest.fixture(scope="module")
def lab():
    from tools.adapters.real import build_test_lab_registry

    return build_test_lab_registry()


def test_live_get_service(lab):
    registry, broker = lab
    params = {"name": os.environ["TESTLAB_SMOKE_SERVICE"], "target_host": os.environ["TESTLAB_SMOKE_HOST"]}
    with broker.step_credential("winrm_jea", "get_service", "INC-9001", 1) as cred:
        res = registry.invoke("winrm_jea", "get_service", params, credential=cred)
    assert res.outcome == InvocationOutcomeEnum.SUCCESS, f"{res.error_code}: {res.error_message}"


def test_live_get_incident(lab):
    registry, broker = lab
    params = {"incident_number": os.environ["TESTLAB_SMOKE_INCIDENT"]}
    with broker.step_credential("servicenow", "get_incident", "INC-9001", 1) as cred:
        res = registry.invoke("servicenow", "get_incident", params, credential=cred)
    assert res.outcome == InvocationOutcomeEnum.SUCCESS, f"{res.error_code}: {res.error_message}"
