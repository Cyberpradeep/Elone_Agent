"""Change freeze calendar (edge case 33)."""

from datetime import datetime

import pytest
from pydantic import ValidationError

from agents.a5_execution.freeze import ChangeFreezeCalendar, FreezeWindow
from contracts.policy import EnvironmentEnum

START, END = datetime(2026, 12, 20), datetime(2027, 1, 3)
INSIDE, OUTSIDE = datetime(2026, 12, 25), datetime(2027, 1, 3)


def _window(**overrides):
    data = dict(name="Year-end freeze", start=START, end=END, environments=["PROD"], reason="Year-end close")
    data.update(overrides)
    return FreezeWindow(**data)


def test_active_inside_window_for_listed_environment():
    cal = ChangeFreezeCalendar([_window()])
    assert cal.active_freeze("t-1", EnvironmentEnum.PROD, INSIDE).name == "Year-end freeze"


def test_not_active_outside_window_or_other_environment():
    cal = ChangeFreezeCalendar([_window()])
    assert cal.active_freeze("t-1", EnvironmentEnum.PROD, OUTSIDE) is None  # End is exclusive
    assert cal.active_freeze("t-1", EnvironmentEnum.TEST, INSIDE) is None


def test_empty_environment_list_freezes_everything():
    cal = ChangeFreezeCalendar([_window(environments=[])])
    assert cal.active_freeze("t-1", EnvironmentEnum.DEV, INSIDE) is not None


def test_tenant_specific_window():
    cal = ChangeFreezeCalendar([_window(tenant_id="t-1")])
    assert cal.active_freeze("t-1", EnvironmentEnum.PROD, INSIDE) is not None
    assert cal.active_freeze("t-2", EnvironmentEnum.PROD, INSIDE) is None


def test_steps_without_environment_are_never_frozen():
    cal = ChangeFreezeCalendar([_window(environments=[])])
    assert cal.active_freeze("t-1", None, INSIDE) is None


def test_add_window_later():
    cal = ChangeFreezeCalendar()
    cal.add(_window())
    assert cal.active_freeze("t-1", EnvironmentEnum.PROD, INSIDE) is not None


def test_window_must_end_after_start():
    with pytest.raises(ValidationError):
        _window(end=START)
