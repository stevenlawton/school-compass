from __future__ import annotations

import json
import logging
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

log = logging.getLogger(__name__)

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
WINDOWS = ("five_hour", "seven_day")
GRACE_SECONDS = 60

GetFn = Callable[[str, dict[str, str]], dict]


@dataclass(frozen=True)
class UsageWindow:
    name: str
    utilization: float
    resets_at: datetime


def _urllib_get(url: str, headers: dict[str, str]) -> dict:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def fetch_usage(token: str, get: GetFn | None = None) -> list[UsageWindow]:
    get = get or _urllib_get
    payload = get(USAGE_URL, {
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
    })
    windows: list[UsageWindow] = []
    for name in WINDOWS:
        entry = payload.get(name)
        if not isinstance(entry, dict) or not entry.get("resets_at"):
            continue
        windows.append(UsageWindow(
            name=name,
            utilization=float(entry.get("utilization") or 0.0),
            resets_at=datetime.fromisoformat(entry["resets_at"]),
        ))
    return windows


class BudgetGate:
    def __init__(
        self,
        threshold_percent: int,
        notify: Callable[[str], None],
        fetch: Callable[[str], list[UsageWindow]] = fetch_usage,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._threshold = threshold_percent
        self._notify = notify
        self._fetch = fetch
        self._sleep = sleep
        self._now = now

    def wait_if_needed(self, token: str) -> None:
        while True:
            try:
                windows = self._fetch(token)
            except Exception as exc:
                log.warning("usage check failed, proceeding: %s", exc)
                return
            exceeded = [w for w in windows if w.utilization >= self._threshold]
            if not exceeded:
                return
            soonest = min(exceeded, key=lambda w: w.resets_at)
            reason = f"{soonest.utilization:.0f}% of the {soonest.name} window used"
            self.wait_until(soonest.resets_at, reason)

    def wait_until(self, resets_at: datetime, reason: str) -> None:
        seconds = max(0.0, (resets_at - self._now()).total_seconds()) + GRACE_SECONDS
        self._notify(f"Pausing: {reason}, resumes at {resets_at:%a %d %b %H:%M %Z}")
        log.info("sleeping %.0fs until %s", seconds, resets_at.isoformat())
        self._sleep(seconds)
        self._notify("Resuming after usage window reset")
