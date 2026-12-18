from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

from .config import Config
from .notifications import Notifications
from .store import Store, StoredEvent
from .telegram import Telegram, escape

log = logging.getLogger(__name__)

DIGEST_DAYS = 14
TICK_SECONDS = 300


def _who(event: StoredEvent) -> str:
    parts = []
    if event.kids:
        parts.append(", ".join(event.kids))
    if event.source:
        parts.append(event.source)
    return " · ".join(parts)


def render_events(events: list[StoredEvent], header: str, empty: str) -> str:
    if not events:
        return f"{header}\n{empty}"
    lines = [header]
    current: date | None = None
    for e in events:
        if e.date != current:
            current = e.date
            lines += ["", f"<b>{e.date:%a %-d %b}</b>"]
        line = "• "
        if e.start_time:
            line += f"{e.start_time} "
        line += escape(e.title)
        who = _who(e)
        if who:
            line += f" — {escape(who)}"
        if e.action:
            line += f" ⚠️ {escape(e.action)}"
            if e.action_due:
                line += f" (by {e.action_due:%-d %b})"
        lines.append(line)
    return "\n".join(lines)


def build_digest(events: list[StoredEvent], today: date, days: int) -> str:
    end = today + timedelta(days=days)
    return render_events(events, f"<b>Coming up, {today:%-d %b} – {end:%-d %b}</b>",
                         "Nothing on the calendar yet.")


def build_reminder(event: StoredEvent, today: date) -> str:
    deadline = event.action_due or event.date
    when = "due today" if deadline == today else f"due tomorrow ({deadline:%a %-d %b})"
    who = _who(event)
    head = "⏰ <b>Reminder</b>" + (f" for {escape(who)}" if who else "")
    return (f"{head}\n{escape(event.action or '')} — {when}\n"
            f"For: {escape(event.title)} on {event.date:%a %-d %b}")


class Scheduler:
    def __init__(self, config: Config, store_factory: Callable[[], Store], telegram: Telegram,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self._config = config
        self._store_factory = store_factory
        self._telegram = telegram
        self._now = now
        self._tz = ZoneInfo(config.timezone)

    def _local_now(self) -> datetime:
        return self._now().astimezone(self._tz)

    def tick(self) -> None:
        now = self._local_now()
        if now.hour < self._config.notify_hour:
            return
        store = self._store_factory()
        notifications = Notifications(self._config, store)
        today = now.date()
        for event in store.reminders_due(today) if notifications.enabled("reminders") else []:
            try:
                self._telegram.send_html(build_reminder(event, today))
                store.mark_reminded(event.id)
                log.info("reminded about %r", event.title)
            except Exception as exc:
                log.error("reminder failed for %r: %s", event.title, exc)
        week = f"{today.isocalendar().year}-W{today.isocalendar().week:02d}"
        if (notifications.enabled("digest") and now.weekday() == self._config.digest_weekday
                and store.get_kv("last_digest") != week):
            try:
                self._send_digest(store, today)
                store.set_kv("last_digest", week)
            except Exception as exc:
                log.error("digest failed: %s", exc)

    def digest_now(self) -> None:
        self._send_digest(self._store_factory(), self._local_now().date())

    def _send_digest(self, store: Store, today: date) -> None:
        events = store.upcoming_events(today, today + timedelta(days=DIGEST_DAYS))
        self._telegram.send_html(build_digest(events, today, DIGEST_DAYS))
        log.info("sent digest with %d event(s)", len(events))

    def run(self, stop: threading.Event, interval: float = TICK_SECONDS) -> None:
        while not stop.is_set():
            try:
                self.tick()
            except Exception as exc:
                log.error("scheduler tick failed: %s", exc, exc_info=True)
            if stop.wait(interval):
                break
