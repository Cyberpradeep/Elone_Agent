"""Alert de-duplication, storm control (edge case 34) and loop limits (edge case 35)."""

from datetime import datetime, timedelta
from itertools import count

import pytest

from events.dedupe import Alert, AlertDeduplicator, DedupeActionEnum
from events.loops import LoopGuard

T0 = datetime(2026, 11, 24, 9, 0, 0)


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


def _alert(host="PRN-SRV-01", check="SpoolerDown", tenant="tenant-01"):
    return Alert(tenant_id=tenant, source="monitoring", host=host, check=check)


@pytest.fixture
def dedupe():
    clock, ids = Clock(), count(2041)
    return AlertDeduplicator(new_issue_id=lambda a: f"INC-{next(ids)}", window_seconds=900, storm_threshold=5,
                             storm_window_seconds=60, clock=clock), clock


def test_first_alert_opens_issue_and_duplicate_is_merged(dedupe):
    d, _ = dedupe
    first = d.ingest(_alert())
    second = d.ingest(_alert(host="prn-srv-01"))  # Case-insensitive host
    assert (first.action, first.issue_id, first.starts_automated_run) == (DedupeActionEnum.NEW, "INC-2041", True)
    assert (second.action, second.issue_id, second.duplicate_count) == (DedupeActionEnum.MERGED_DUPLICATE, "INC-2041", 2)
    assert not second.starts_automated_run


def test_different_check_or_tenant_is_a_new_issue(dedupe):
    d, _ = dedupe
    d.ingest(_alert())
    assert d.ingest(_alert(check="DiskFull")).action == DedupeActionEnum.NEW
    assert d.ingest(_alert(tenant="tenant-02")).action == DedupeActionEnum.NEW


def test_duplicate_after_window_opens_new_issue(dedupe):
    d, clock = dedupe
    d.ingest(_alert())
    clock.advance(901)
    assert d.ingest(_alert()).action == DedupeActionEnum.NEW


def test_window_slides_with_each_duplicate(dedupe):
    d, clock = dedupe
    d.ingest(_alert())
    for _ in range(3):
        clock.advance(600)
        assert d.ingest(_alert()).action == DedupeActionEnum.MERGED_DUPLICATE


def test_closed_issue_lets_alert_open_a_new_one(dedupe):
    d, _ = dedupe
    first = d.ingest(_alert())
    d.close_issue(first.issue_id)
    assert d.ingest(_alert()).action == DedupeActionEnum.NEW


def test_alerts_caused_by_engine_run_join_that_run(dedupe):
    d, _ = dedupe
    d.mark_run_active("tenant-01", "PRN-SRV-01", "INC-2041")
    merged = d.ingest(_alert(check="ServiceRestarted"))
    assert (merged.action, merged.issue_id, merged.starts_automated_run) == (
        DedupeActionEnum.MERGED_ACTIVE_RUN, "INC-2041", False)
    d.clear_run("tenant-01", "PRN-SRV-01")
    assert d.ingest(_alert(check="ServiceRestarted")).action == DedupeActionEnum.NEW


def test_alert_storm_is_folded_into_one_issue(dedupe):
    """Edge case 34: 5 new alerts a minute is the limit; the rest become one storm issue."""
    d, clock = dedupe
    new = [d.ingest(_alert(host=f"WKS-{n:04d}")) for n in range(5)]
    assert all(x.action == DedupeActionEnum.NEW for x in new)
    storm = [d.ingest(_alert(host=f"WKS-{n:04d}")) for n in range(5, 25)]
    assert {x.action for x in storm} == {DedupeActionEnum.STORM_SUPPRESSED}
    assert len({x.issue_id for x in storm}) == 1 and storm[-1].duplicate_count == 20
    assert not any(x.starts_automated_run for x in storm)
    clock.advance(61)
    assert d.ingest(_alert(host="WKS-9999")).action == DedupeActionEnum.NEW


def test_storm_does_not_hide_duplicates_of_open_issues(dedupe):
    d, _ = dedupe
    first = d.ingest(_alert())
    for n in range(10):
        d.ingest(_alert(host=f"WKS-{n:04d}"))
    assert d.ingest(_alert()).issue_id == first.issue_id


# --- loop limits ---


def test_remediation_loop_is_stopped_after_limit():
    """Edge case 35: the same fix keeps not holding."""
    clock = Clock()
    guard = LoopGuard(max_runs_per_target=3, run_window_seconds=3600, clock=clock)
    for _ in range(3):
        assert guard.check_run("tenant-01", "PRN-SRV-01", "SOP-WIN-014").allowed
        guard.record_run("tenant-01", "prn-srv-01", "SOP-WIN-014")
    blocked = guard.check_run("tenant-01", "PRN-SRV-01", "SOP-WIN-014")
    assert not blocked.allowed and blocked.reason.startswith("REMEDIATION_LOOP")
    assert guard.check_run("tenant-01", "PRN-SRV-01", "SOP-NET-006").allowed  # Other SOP
    assert guard.check_run("tenant-02", "PRN-SRV-01", "SOP-WIN-014").allowed  # Other tenant
    clock.advance(3601)
    assert guard.check_run("tenant-01", "PRN-SRV-01", "SOP-WIN-014").allowed


def test_event_loop_limit_per_run():
    guard = LoopGuard(max_events_per_run=3)
    decisions = [guard.count_event("tenant-01", "INC-2041") for _ in range(4)]
    assert [d.allowed for d in decisions] == [True, True, True, False]
    assert decisions[-1].reason.startswith("EVENT_LOOP")
    assert guard.count_event("tenant-01", "INC-2042").allowed
    guard.reset_run("tenant-01", "INC-2041")
    assert guard.count_event("tenant-01", "INC-2041").allowed
