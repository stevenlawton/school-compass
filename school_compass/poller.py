from __future__ import annotations

import dataclasses
import logging
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

from . import linkfetch, render
from .authcheck import fact_sender_trusted, sender_domain
from .budget_gate import BudgetGate
from .calendar_link import CalendarEvent, build_google_calendar_url
from .config import Config
from .credentials import ClaudeToken, TokenExpired, TokenUnavailable
from .linkfetch import LinkResult
from .mailbox import Email, Mailbox
from .notifications import Notifications
from .profiles import MAX_SOURCE_LENGTH, Profiles
from .store import Store
from .summariser import ExtractedEvent, RateLimited, SummariseFailed, Summariser, filter_events
from .telegram import MAX_HEADER, Telegram, cap
from .textsafe import header_text

log = logging.getLogger(__name__)

FORCE_KEY = "force_run"


class ForcedRun(Exception):
    """Raised inside a budget wait when /run or /replay asks to go now."""


def format_when(event: ExtractedEvent) -> str:
    day = f"{event.date:%a %d %b %Y}"
    if event.start_time is None:
        return f"{day} (all day)"
    start = f"{event.start_time:%H:%M}"
    if event.end_time is None:
        return f"{day}, {start}"
    return f"{day}, {start}–{event.end_time:%H:%M}"


def calendar_title(title: str, kids: tuple[str, ...], all_kids: int) -> str:
    if not kids:
        return title
    prefix = "Kids" if len(kids) == all_kids and all_kids > 1 else " & ".join(kids)
    return f"{prefix}: {title}"


def event_to_calendar(event: ExtractedEvent, email: Email, kids: tuple[str, ...] = (),
                      all_kids: int = 0) -> CalendarEvent:
    parts = [event.details] if event.details else []
    if event.action_required:
        parts.append(f"Action: {event.action_required}")
    parts.append(f"From: {header_text(email.subject)} — {header_text(email.sender)}")
    return CalendarEvent(
        title=calendar_title(event.title, kids, all_kids),
        date=event.date,
        start_time=event.start_time,
        end_time=event.end_time,
        location=event.location,
        details="\n\n".join(parts),
    )


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _completion_text(total: int, done: int, failed: int, dates: int, facts: int, since) -> str:
    if total == 0:
        return f"✅ Manual run complete: no new emails since {since.isoformat()}"
    if failed:
        return (f"✅ Manual run complete: {done} of {total} email{'s' if total != 1 else ''} done, "
                f"{failed} failed (will retry next cycle)")
    parts = [_plural(done, "email"), _plural(dates, "date")]
    if facts:
        parts.append(f"{facts} new fact{'s' if facts != 1 else ''}")
    return "✅ Manual run complete: " + ", ".join(parts)


class Poller:
    def __init__(
        self,
        config: Config,
        store: Store,
        mailbox: Mailbox,
        telegram: Telegram,
        gate: BudgetGate,
        summariser_factory: Callable[[str], Summariser],
        read_token: Callable[[], ClaudeToken],
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        link_fetcher: Callable[..., LinkResult] = linkfetch.fetch_links,
    ) -> None:
        self._config = config
        self._store = store
        self._mailbox = mailbox
        self._telegram = telegram
        self._gate = gate
        self._summariser_factory = summariser_factory
        self._read_token = read_token
        self._sleep = sleep
        self._now = now
        self._link_fetcher = link_fetcher
        self._token_nudged = False
        self.profiles = Profiles(config.data_dir / "profiles")
        self.notifications = Notifications(config, store)
        self.wake = threading.Event()

    def _take_force(self) -> bool:
        forced = self._store.get_kv(FORCE_KEY) == "1"
        if forced:
            self._store._conn.execute("delete from kv where key = ?", (FORCE_KEY,))
            self._store._conn.commit()
        return forced

    def gate_sleep(self, seconds: float) -> None:
        """Sleep for the budget gate; a forced /run or /replay aborts the wait."""
        woken = self.wake.wait(seconds)
        self.wake.clear()
        if woken and self._take_force():
            log.info("budget wait aborted by /run")
            raise ForcedRun

    def run_forever(self) -> None:
        interval = self._config.poll_interval_minutes * 60
        while True:
            self.wake.clear()
            self.run_once()
            log.info("waiting up to %d minutes", self._config.poll_interval_minutes)
            if self.wake.wait(interval):
                log.info("woken early")

    def run_once(self) -> None:
        try:
            token = self._read_token()
        except (TokenExpired, TokenUnavailable) as exc:
            log.warning("claude token problem: %s", exc)
            if not self._token_nudged:
                self._notify("system", "Claude token unavailable or expired. Open Claude Code on "
                             "the desktop to refresh it; school-compass will retry next cycle.")
                self._token_nudged = True
            return
        self._token_nudged = False

        forced = self._take_force()
        if forced:
            log.info("forced run: skipping the budget gate")
        else:
            try:
                self._gate.wait_if_needed(token.access_token)
            except ForcedRun:
                forced = True

        lookback = self._config.lookback_days
        replay = self._store.get_kv("replay_days")
        if replay:
            lookback = int(replay)
            self._store._conn.execute("delete from kv where key = 'replay_days'")
            self._store._conn.commit()
        since = (self._now() - timedelta(days=lookback)).date()
        self._store.set_kv("last_run", self._now().isoformat())
        attachment_root = self._config.data_dir / "attachments"
        try:
            emails = self._mailbox.fetch_new(since, self._store.is_processed, attachment_root)
        except Exception as exc:
            log.error("mailbox fetch failed: %s", exc)
            if forced:
                self._notify("manual", f"❌ Manual run failed: mailbox unreachable ({exc})")
            return
        log.info("%d new email(s) since %s", len(emails), since)

        done = failed = dates = facts = 0
        summariser = self._summariser_factory(token.access_token)
        for email in sorted(emails, key=lambda e: e.date):
            try:
                sent_dates, new_facts = self._process(email, summariser)
                done += 1
                dates += sent_dates
                facts += new_facts
            except RateLimited as exc:
                log.warning("rate limited by claude: %s", exc)
                if forced:
                    self._notify("manual", f"⏸ Manual run stopped: Claude reported a usage limit ({exc})")
                    return
                self._gate.wait_until(self._now() + timedelta(hours=1),
                                      f"claude reported a usage limit ({exc})")
                return
            except SummariseFailed as exc:
                failed += 1
                log.error("summarise failed for %s: %s", email.message_id, exc)
            except Exception as exc:
                failed += 1
                log.error("failed to process %s: %s", email.message_id, exc, exc_info=True)
            finally:
                shutil.rmtree(email.attachment_dir, ignore_errors=True)

        if forced:
            self._notify("manual", _completion_text(len(emails), done, failed, dates, facts, since))

    def _render_options(self, email: Email) -> dict:
        config = self._config
        if not (config.render_url and config.render_domains):
            return {}
        if not fact_sender_trusted(email.sender, email.auth_results, config.fact_sender_domains):
            return {}
        return {"render": render.Renderer(config.render_url), "render_domains": config.render_domains}

    def _fetch_links(self, email: Email) -> LinkResult:
        try:
            result = self._link_fetcher(email.html_links, self._config.link_domains,
                                        email.attachment_dir / "links", **self._render_options(email))
        except Exception as exc:
            log.error("link fetch failed for %s: %s", email.message_id, exc)
            return LinkResult((), ())
        for url, reason in result.skipped:
            log.info("link not followed (%s): %s", linkfetch.host_of(url), reason)
        return result

    def _process(self, email: Email, summariser: Summariser) -> tuple[int, int]:
        links = self._fetch_links(email)
        email = dataclasses.replace(email, linked_files=links.files)
        log.info("summarising %s: %s", email.message_id, header_text(email.subject))
        kids = self._config.kids
        summary, dropped = filter_events(summariser.summarise(email), self._config.audiences, kids)
        for event in dropped:
            log.info("dropping event %r for audience %r", event.title, event.audience)
        loud = self.notifications.enabled("emails")
        subject = cap(header_text(email.subject), MAX_HEADER)
        sender = cap(header_text(email.sender), MAX_HEADER)
        if loud:
            self._telegram.send_summary(summary.headline, list(summary.summary), sender,
                                        subject, summary.kids, summary.source)
            for attachment in email.attachments:
                if not attachment.forward:
                    continue
                try:
                    self._telegram.send_document(attachment.path, subject)
                except Exception as exc:
                    log.error("could not send attachment %s: %s", attachment.filename, exc)
            unexpected = sum(1 for _, reason in links.skipped if reason not in linkfetch.ROUTINE_SKIPS)
            if unexpected:
                self._notify("emails", f"🔗 {unexpected} link(s) not followed")
        sent_dates = 0
        today = self._now().astimezone(ZoneInfo(self._config.timezone)).date()
        for event in summary.events:
            names = event.kids
            if event.date < today:
                log.info("skipping past date %r on %s", event.title, event.date)
                continue
            if self._store.similar_event_exists(event.date, names, event.title):
                log.info("skipping duplicate date %r on %s", event.title, event.date)
                continue
            url = build_google_calendar_url(event_to_calendar(event, email, names, len(kids)),
                                            self._config.timezone)
            if loud:
                self._telegram.send_event(event.title, format_when(event), event.location,
                                          event.details, event.action_required, url,
                                          f"{subject} — {sender}", names, summary.source)
            self._store.record_event(
                email.message_id, event.title, date=event.date,
                start_time=f"{event.start_time:%H:%M}" if event.start_time else None,
                end_time=f"{event.end_time:%H:%M}" if event.end_time else None,
                location=event.location, action=event.action_required, action_due=event.action_due,
                kids=names, source=summary.source, url=url)
            sent_dates += 1
        new_facts, rejected = self._learn_facts(email, summary.facts)
        if rejected:
            self._notify("emails", f"⚠️ {rejected} fact(s) rejected")
        self._store.mark_processed(email.message_id, email.subject)
        result = (sent_dates, new_facts)
        log.info("sent summary (kids=%s source=%s) and %d event(s) %s for %s", ",".join(summary.kids) or "-",
                 summary.source or "-",
                 len(summary.events), [f"{e.title}[{','.join(e.kids)}]" for e in summary.events],
                 email.message_id)
        return result

    def _learn_facts(self, email: Email, facts: tuple[tuple[str, str], ...]) -> tuple[int, int]:
        if not facts:
            return 0, 0
        if not fact_sender_trusted(email.sender, email.auth_results, self._config.fact_sender_domains):
            log.info("ignoring %d fact(s) from untrusted sender for %s", len(facts), email.message_id)
            return 0, 0
        subjects = {s.casefold(): s for s in (*(k.name for k in self._config.kids), *self._config.sources)}
        domain = sender_domain(email.sender)
        provenance = f"{domain} {email.message_id[:max(MAX_SOURCE_LENGTH - len(domain) - 1, 0)]}"
        learned = rejected = 0
        for about, fact in facts:
            subject = subjects.get(about.strip().casefold())
            if subject is None:
                log.info("rejected fact about unknown subject for %s", email.message_id)
                rejected += 1
                continue
            stored = self.profiles.add(subject, fact, provenance, email.date.date())
            if stored is None:
                if self.profiles.last_rejected:
                    log.info("rejected invalid fact about %s for %s", subject, email.message_id)
                    rejected += 1
                continue
            learned += 1
            log.info("learned about %s: %s", subject, stored)
            fact_id = self._store.add_pending_fact(subject, stored)
            try:
                message_id = self._telegram.send_fact(subject, stored, fact_id,
                                                      replaces=self.profiles.last_replaced)
                if message_id:
                    self._store.set_fact_message(fact_id, message_id)
            except Exception as exc:
                log.error("could not announce fact: %s", exc)
        return learned, rejected

    def _notify(self, channel: str, text: str) -> None:
        if not self.notifications.enabled(channel):
            log.info("suppressed %s notification: %s", channel, text)
            return
        try:
            self._telegram.send_note(text)
        except Exception as exc:
            log.error("telegram note failed: %s", exc)
