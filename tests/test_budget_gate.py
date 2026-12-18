from datetime import datetime, timedelta, timezone

import pytest

from school_compass.budget_gate import BudgetGate, UsageWindow, fetch_usage

T0 = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)


def test_fetch_usage_parses_windows():
    seen = {}

    def get(url, headers):
        seen["url"], seen["headers"] = url, headers
        return {
            "five_hour": {"utilization": 25.0, "resets_at": "2026-09-10T12:49:59.716753+00:00"},
            "seven_day": {"utilization": 45.0, "resets_at": "2026-09-13T08:59:59+00:00"},
            "seven_day_opus": None,
        }

    windows = fetch_usage("tok", get=get)
    assert seen["url"] == "https://api.anthropic.com/api/oauth/usage"
    assert seen["headers"]["Authorization"] == "Bearer tok"
    assert seen["headers"]["anthropic-beta"] == "oauth-2025-04-20"
    assert windows == [
        UsageWindow("five_hour", 25.0, datetime(2026, 9, 10, 12, 49, 59, 716753, tzinfo=timezone.utc)),
        UsageWindow("seven_day", 45.0, datetime(2026, 9, 13, 8, 59, 59, tzinfo=timezone.utc)),
    ]


def test_fetch_usage_skips_windows_without_reset():
    def get(url, headers):
        return {"five_hour": {"utilization": 0.0, "resets_at": None}, "seven_day": None}

    assert fetch_usage("tok", get=get) == []


class Clock:
    def __init__(self, start):
        self.t = start
        self.slept = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.t += timedelta(seconds=seconds)


def _gate(clock, fetch, notes, threshold=90):
    return BudgetGate(threshold, notes.append, fetch=fetch, sleep=clock.sleep, now=clock.now)


def test_under_threshold_does_not_wait():
    clock, notes = Clock(T0), []
    fetch = lambda tok: [UsageWindow("five_hour", 50.0, T0 + timedelta(hours=1))]
    _gate(clock, fetch, notes).wait_if_needed("tok")
    assert clock.slept == [] and notes == []


def test_at_threshold_waits_until_reset_plus_grace_then_rechecks():
    clock, notes = Clock(T0), []
    calls = []

    def fetch(tok):
        calls.append(clock.t)
        if len(calls) == 1:
            return [UsageWindow("five_hour", 95.0, T0 + timedelta(minutes=30))]
        return [UsageWindow("five_hour", 3.0, T0 + timedelta(hours=5))]

    _gate(clock, fetch, notes).wait_if_needed("tok")
    assert clock.slept == [30 * 60 + 60]
    assert len(calls) == 2
    assert "95%" in notes[0] and "five_hour" in notes[0]
    assert notes[1].startswith("Resuming")


def test_picks_the_earliest_reset_among_exceeded_windows():
    clock, notes = Clock(T0), []
    first = [
        UsageWindow("five_hour", 99.0, T0 + timedelta(hours=2)),
        UsageWindow("seven_day", 92.0, T0 + timedelta(hours=1)),
    ]
    responses = iter([first, [UsageWindow("five_hour", 1.0, T0 + timedelta(hours=9))]])
    _gate(clock, lambda tok: next(responses), notes).wait_if_needed("tok")
    assert clock.slept == [3600 + 60]


def test_reset_in_the_past_waits_only_grace():
    clock, notes = Clock(T0), []
    responses = iter([[UsageWindow("five_hour", 99.0, T0 - timedelta(minutes=5))],
                      [UsageWindow("five_hour", 1.0, T0 + timedelta(hours=5))]])
    _gate(clock, lambda tok: next(responses), notes).wait_if_needed("tok")
    assert clock.slept == [60]


def test_fetch_failure_proceeds_without_waiting():
    clock, notes = Clock(T0), []

    def fetch(tok):
        raise ConnectionError("boom")

    _gate(clock, fetch, notes).wait_if_needed("tok")
    assert clock.slept == [] and notes == []


def test_wait_until_sleeps_and_notifies():
    clock, notes = Clock(T0), []
    gate = _gate(clock, lambda tok: [], notes)
    gate.wait_until(T0 + timedelta(minutes=10), "claude reported a usage limit")
    assert clock.slept == [600 + 60]
    assert "claude reported a usage limit" in notes[0]
    assert notes[1].startswith("Resuming")
