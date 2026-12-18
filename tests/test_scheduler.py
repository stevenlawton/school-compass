import threading
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from school_compass.config import Config
from school_compass.scheduler import Scheduler, build_digest, build_reminder
from school_compass.store import Store, StoredEvent

LONDON = ZoneInfo("Europe/London")


def _cfg(tmp_path, **extra):
    env = {"EMAIL_USER": "u", "EMAIL_APP_PASSWORD": "p", "TELEGRAM_BOT_TOKEN": "t",
           "TELEGRAM_CHAT_ID": "c", "DATA_DIR": str(tmp_path / "data"),
           "KIDS": "Alex: Year 4; Sam: Year 2", "NOTIFICATIONS": "all"}
    env.update(extra)
    return Config.from_env(env)


class FakeTelegram:
    def __init__(self):
        self.sent = []

    def send_html(self, text):
        self.sent.append(text)
        return 1


def _ev(id=1, title="Sports day", d=date(2026, 9, 20), start="09:30", action="Return slip",
        due=date(2026, 9, 18), kids=("Alex",), source="School", url="https://c"):
    return StoredEvent(id, "<m>", title, d, start, None, "Field", action, due, kids, source, url)


def test_config_defaults_for_schedule(tmp_path):
    cfg = _cfg(tmp_path)
    assert cfg.notify_hour == 7 and cfg.digest_weekday == 0
    cfg = _cfg(tmp_path, NOTIFY_HOUR="8", DIGEST_WEEKDAY="6")
    assert cfg.notify_hour == 8 and cfg.digest_weekday == 6


def test_build_digest_groups_by_day_with_kids_and_source():
    events = [
        _ev(1, "Sports day", date(2026, 9, 20), "09:30", kids=("Alex", "Sam")),
        _ev(2, "Inset day", date(2026, 9, 21), None, action=None, due=None, kids=("Alex", "Sam")),
        _ev(3, "Cubs camp", date(2026, 9, 21), "18:00", kids=("Alex",), source="Cubs"),
    ]
    text = build_digest(events, date(2026, 9, 14), 14)
    assert text.startswith("<b>Coming up, 14 Sep – 28 Sep</b>")
    assert "<b>Sun 20 Sep</b>\n• 09:30 Sports day — Alex, Sam · School ⚠️ Return slip (by 18 Sep)" in text
    assert "<b>Mon 21 Sep</b>\n• Inset day — Alex, Sam · School\n• 18:00 Cubs camp — Alex · Cubs ⚠️" in text


def test_build_digest_empty():
    assert build_digest([], date(2026, 9, 14), 14) == "<b>Coming up, 14 Sep – 28 Sep</b>\nNothing on the calendar yet."


def test_build_reminder_text():
    text = build_reminder(_ev(), date(2026, 9, 17))
    assert text == ("⏰ <b>Reminder</b> for Alex · School\nReturn slip — due tomorrow (Fri 18 Sep)\n"
                    "For: Sports day on Sun 20 Sep")
    text = build_reminder(_ev(due=None), date(2026, 9, 19))
    assert "due tomorrow (Sun 20 Sep)" in text
    text = build_reminder(_ev(), date(2026, 9, 18))
    assert "due today" in text


def _scheduler(tmp_path, now_local, telegram=None):
    cfg = _cfg(tmp_path)
    telegram = telegram or FakeTelegram()
    store = Store(cfg.data_dir / "state.db")
    sched = Scheduler(cfg, lambda: store, telegram, now=lambda: now_local.astimezone(timezone.utc))
    return sched, store, telegram


def test_tick_sends_reminders_after_notify_hour_only(tmp_path):
    early = datetime(2026, 9, 17, 6, 30, tzinfo=LONDON)
    sched, store, telegram = _scheduler(tmp_path, early)
    store.record_event("<m>", "Sports day", date=date(2026, 9, 20), action="Return slip",
                       action_due=date(2026, 9, 18), kids=("Alex",), source="School")
    sched.tick()
    assert telegram.sent == []
    sched._now = lambda: datetime(2026, 9, 17, 7, 5, tzinfo=LONDON).astimezone(timezone.utc)
    sched.tick()
    assert len(telegram.sent) == 1 and "Return slip" in telegram.sent[0]
    sched.tick()
    assert len(telegram.sent) == 1


def test_tick_sends_digest_once_per_week_on_digest_day(tmp_path):
    monday = datetime(2026, 9, 14, 7, 10, tzinfo=LONDON)  # Monday
    sched, store, telegram = _scheduler(tmp_path, monday)
    sched.tick()
    assert len(telegram.sent) == 1 and telegram.sent[0].startswith("<b>Coming up")
    sched.tick()
    assert len(telegram.sent) == 1
    assert store.get_kv("last_digest") == "2026-W38"
    sched._now = lambda: datetime(2026, 9, 15, 7, 10, tzinfo=LONDON).astimezone(timezone.utc)
    sched.tick()
    assert len(telegram.sent) == 1


def test_digest_now_sends_regardless_of_day(tmp_path):
    sched, store, telegram = _scheduler(tmp_path, datetime(2026, 9, 16, 12, 0, tzinfo=LONDON))
    sched.digest_now()
    assert telegram.sent[0].startswith("<b>Coming up, 16 Sep – 30 Sep</b>")


def test_run_loop_ticks_until_stopped(tmp_path):
    sched, store, telegram = _scheduler(tmp_path, datetime(2026, 9, 16, 12, 0, tzinfo=LONDON))
    stop = threading.Event()
    ticks = []

    def tick():
        ticks.append(1)
        if len(ticks) == 3:
            stop.set()

    sched.tick = tick
    sched.run(stop, interval=0)
    assert len(ticks) == 3


def test_default_channels_silence_reminders_and_digest(tmp_path):
    cfg = _cfg(tmp_path, NOTIFICATIONS="emails,manual")
    telegram = FakeTelegram()
    store = Store(cfg.data_dir / "state.db")
    monday = datetime(2026, 9, 14, 7, 10, tzinfo=LONDON)
    sched = Scheduler(cfg, lambda: store, telegram, now=lambda: monday.astimezone(timezone.utc))
    store.record_event("<m>", "Sports day", date=date(2026, 9, 16), action="Return slip",
                       action_due=date(2026, 9, 15), kids=("Alex",), source="School")
    sched.tick()
    assert telegram.sent == []
    assert store.get_kv("last_digest") is None
    assert len(store.reminders_due(date(2026, 9, 14))) == 1


def test_digest_now_ignores_channel_setting(tmp_path):
    cfg = _cfg(tmp_path, NOTIFICATIONS="none")
    telegram = FakeTelegram()
    store = Store(cfg.data_dir / "state.db")
    sched = Scheduler(cfg, lambda: store, telegram,
                      now=lambda: datetime(2026, 9, 16, 12, 0, tzinfo=LONDON).astimezone(timezone.utc))
    sched.digest_now()
    assert telegram.sent and telegram.sent[0].startswith("<b>Coming up")
