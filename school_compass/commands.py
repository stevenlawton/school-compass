from __future__ import annotations

import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

from .budget_gate import UsageWindow, fetch_usage
from .config import Config
from .notifications import CHANNELS, OPTIONAL_CHANNELS, Notifications
from .profiles import Profiles
from .scheduler import render_events
from .store import Store
from .telegram import MAX_LEN, Telegram, escape

log = logging.getLogger(__name__)

DATES_LOOKBACK_DAYS = 3

HELP = """<b>school-compass commands</b>
/profile [name] — facts known about a kid or organisation (all if no name)
/learn name: fact — add a fact by hand
/forget name: words — remove facts containing those words
/review [name] — re-post unconfirmed facts with 👍/👎 buttons
/digest — what's coming up in the next two weeks
/dates — every date from three days ago onward, oldest first
/notify [channel on|off] — which messages the bot may send
/kids — the configured kids and sources
/status — usage windows, last run, counts
/run — check the mailbox now
/replay N — re-send everything processed in the last N days
/help — this list"""


def _chunks(text: str, limit: int = MAX_LEN) -> list[str]:
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        candidate = f"{current}\n{line}" if current else line
        if current and len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    return chunks + [current] if current else chunks


class Commander:
    def __init__(self, config: Config, store: Store, profiles: Profiles, telegram: Telegram,
                 wake: threading.Event,
                 fetch_usage: Callable[[str], list[UsageWindow]] = fetch_usage,
                 read_token: Callable[[], str] = lambda: "",
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self._config = config
        self._store = store
        self._profiles = profiles
        self._telegram = telegram
        self._wake = wake
        self._fetch_usage = fetch_usage
        self._read_token = read_token
        self._now = now
        self._subjects = tuple(k.name for k in config.kids) + config.sources
        self._notifications = Notifications(config, store)
        self.digest_now: Callable[[], None] = lambda: self._telegram.send_html("Digest not available")

    def handle(self, update: dict) -> None:
        if "callback_query" in update:
            self._callback(update["callback_query"])
            return
        message = update.get("message") or {}
        chat_id = str((message.get("chat") or {}).get("id", ""))
        text = (message.get("text") or "").strip()
        if chat_id != str(self._telegram.chat_id) or not text.startswith("/"):
            return
        command, _, rest = text.partition(" ")
        command = command.split("@")[0].lower()
        rest = rest.strip()
        handler = {
            "/help": self._help, "/start": self._help, "/profile": self._profile,
            "/learn": self._learn, "/forget": self._forget, "/kids": self._kids,
            "/review": self._review, "/digest": self._digest, "/notify": self._notify,
            "/dates": self._dates,
            "/status": self._status, "/run": self._run, "/replay": self._replay,
        }.get(command)
        if handler is None:
            self._telegram.send_html(f"Unknown command {escape(command)}. Try /help")
            return
        try:
            handler(rest)
        except Exception as exc:
            log.error("command %s failed: %s", command, exc, exc_info=True)
            self._telegram.send_note(f"That failed: {exc}")

    def _subject(self, name: str) -> str | None:
        for subject in self._subjects:
            if subject.lower() == name.strip().lower():
                return subject
        return None

    def _help(self, rest: str) -> None:
        self._telegram.send_html(HELP)

    def _profile(self, rest: str) -> None:
        if rest:
            subject = self._subject(rest)
            if subject is None:
                self._telegram.send_html(f"Unknown name {escape(rest)}. Known: {escape(', '.join(self._subjects))}")
                return
            self._telegram.send_html(self._render(subject))
            return
        self._telegram.send_html("\n\n".join(self._render(s) for s in self._subjects))

    def _render(self, subject: str) -> str:
        facts = self._profiles.facts(subject)
        body = "\n".join(f"• {escape(f.text)}" for f in facts) if facts else "nothing yet"
        return f"<b>{escape(subject)}</b>\n{body}"

    def _split(self, rest: str, usage: str) -> tuple[str, str] | None:
        name, sep, value = rest.partition(":")
        subject = self._subject(name) if sep else None
        if subject is None or not value.strip():
            self._telegram.send_html(f"Usage: {escape(usage)}")
            return None
        return subject, value.strip()

    def _learn(self, rest: str) -> None:
        parsed = self._split(rest, "/learn name: fact")
        if not parsed:
            return
        subject, fact = parsed
        if self._profiles.add(subject, fact, "telegram", self._now().date(), trusted=True):
            self._telegram.send_html(f"Noted for <b>{escape(subject)}</b>: {escape(fact)}")
        elif self._profiles.last_rejected:
            self._telegram.send_html(
                escape("Rejected: not a valid fact (one line, up to 300 characters, no links, "
                       "no instruction-like text)"))
        else:
            self._telegram.send_html(f"Already knew that about {escape(subject)}")

    def _forget(self, rest: str) -> None:
        parsed = self._split(rest, "/forget name: words")
        if not parsed:
            return
        subject, fragment = parsed
        removed = self._profiles.remove(subject, fragment)
        if removed:
            self._telegram.send_html(f"Forgot {removed} fact(s) about {escape(subject)}")
        else:
            self._telegram.send_html(f"No fact about {escape(subject)} contains {escape(fragment)}")

    def _review(self, rest: str) -> None:
        subjects = self._subjects
        if rest:
            subject = self._subject(rest)
            if subject is None:
                self._telegram.send_html(f"Unknown name {escape(rest)}")
                return
            subjects = (subject,)
        posted = 0
        for subject in subjects:
            for fact in self._profiles.facts(subject):
                if self._store.fact_status(subject, fact.text) in ("pending", "confirmed"):
                    continue
                fact_id = self._store.add_pending_fact(subject, fact.text)
                message_id = self._telegram.send_fact(subject, fact.text, fact_id)
                if message_id:
                    self._store.set_fact_message(fact_id, message_id)
                posted += 1
        if not posted:
            self._telegram.send_html("Nothing left to review")

    def _notify(self, rest: str) -> None:
        if not rest:
            self._telegram.send_html("<b>Notifications</b>\n" + escape(self._notifications.describe())
                                     + "\n\nChange with /notify &lt;channel&gt; on|off")
            return
        parts = rest.split()
        if len(parts) != 2 or parts[0].lower() not in OPTIONAL_CHANNELS \
                or parts[1].lower() not in ("on", "off"):
            self._telegram.send_html("Usage: /notify &lt;channel&gt; on|off\nChannels: "
                                     + escape(", ".join(OPTIONAL_CHANNELS)))
            return
        channel, state = parts[0].lower(), parts[1].lower() == "on"
        self._notifications.set(channel, state)
        self._telegram.send_html(f"{escape(channel)} notifications {'on' if state else 'off'}")

    def _digest(self, rest: str) -> None:
        self.digest_now()

    def _dates(self, rest: str) -> None:
        today = self._now().astimezone(ZoneInfo(self._config.timezone)).date()
        start = today - timedelta(days=DATES_LOOKBACK_DAYS)
        text = render_events(self._store.events_since(start), f"<b>Dates from {start:%-d %b}</b>",
                             "Nothing recorded from then on.")
        for chunk in _chunks(text):
            self._telegram.send_html(chunk)

    def _kids(self, rest: str) -> None:
        lines = [f"• {escape(k.name)}: {escape(', '.join(k.groups))}" for k in self._config.kids]
        if self._config.sources:
            lines.append(f"Sources: {escape('; '.join(self._config.sources))}")
        self._telegram.send_html("\n".join(lines) or "No kids configured")

    def _status(self, rest: str) -> None:
        lines = []
        try:
            for w in self._fetch_usage(self._read_token()):
                lines.append(f"{w.name}: {w.utilization:.0f}% (resets {w.resets_at:%a %H:%M})")
        except Exception as exc:
            lines.append(f"usage unavailable: {exc}")
        last = self._store.get_kv("last_run")
        if last:
            lines.append(f"last run: {datetime.fromisoformat(last):%Y-%m-%d %H:%M} UTC")
        processed = self._store._conn.execute("select count(*) from processed").fetchone()[0]
        events = self._store._conn.execute("select count(*) from events").fetchone()[0]
        lines.append(f"{processed} email(s) processed, {events} date(s) sent")
        self._telegram.send_html(escape("\n".join(lines)))

    def _run(self, rest: str) -> None:
        self._store.set_kv("force_run", "1")
        self._wake.set()
        self._telegram.send_html("Checking the mailbox now (ignoring the usage limit)")

    def _replay(self, rest: str) -> None:
        if not re.fullmatch(r"\d{1,2}", rest or ""):
            self._telegram.send_html("Usage: /replay N (days, 1-99)")
            return
        days = int(rest)
        since = (self._now() - timedelta(days=days)).isoformat()
        removed = self._store.forget_processed_since(since)
        self._store.set_kv("replay_days", str(days))
        self._store.set_kv("force_run", "1")
        self._wake.set()
        self._telegram.send_html(f"Replaying the last {days} day(s): {removed} email(s) queued")

    def _callback(self, query: dict) -> None:
        cb_id = str(query.get("id", ""))
        data = str(query.get("data") or "")
        message = query.get("message") or {}
        chat_id = str((message.get("chat") or {}).get("id", ""))
        if chat_id != str(self._telegram.chat_id):
            self._telegram.answer_callback(cb_id, "Not for this chat")
            return
        m = re.fullmatch(r"fact:(ok|no):(\d+)", data)
        if not m:
            self._telegram.answer_callback(cb_id, "Unknown button")
            return
        verdict, fact_id = m.group(1), int(m.group(2))
        pending = self._store.pending_fact(fact_id)
        if pending is None:
            self._telegram.answer_callback(cb_id, "Already handled")
            return
        about, fact, message_id = pending
        if verdict == "no":
            self._profiles.remove_exact(about, fact)
            self._store.resolve_fact(fact_id, "rejected")
            self._telegram.answer_callback(cb_id, "Forgotten")
        else:
            self._store.resolve_fact(fact_id, "confirmed")
            self._telegram.answer_callback(cb_id, "Kept")
        if message_id:
            self._telegram.clear_buttons(message_id)
