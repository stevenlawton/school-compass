from school_compass.store import Store


def test_unknown_id_is_not_processed(tmp_path):
    with Store(tmp_path / "state.db") as store:
        assert store.is_processed("<a@b>") is False


def test_mark_then_is_processed(tmp_path):
    with Store(tmp_path / "state.db") as store:
        store.mark_processed("<a@b>", "Welcome back")
        assert store.is_processed("<a@b>") is True


def test_mark_is_idempotent(tmp_path):
    with Store(tmp_path / "state.db") as store:
        store.mark_processed("<a@b>", "Welcome back")
        store.mark_processed("<a@b>", "Welcome back")
        assert store.is_processed("<a@b>") is True


def test_persists_across_instances(tmp_path):
    path = tmp_path / "state.db"
    with Store(path) as store:
        store.mark_processed("<a@b>", "x")
    with Store(path) as store:
        assert store.is_processed("<a@b>") is True


def test_record_event_stores_row(tmp_path):
    with Store(tmp_path / "state.db") as store:
        store.record_event("<a@b>", "Sports day", "2026-09-20")
        rows = store._conn.execute("select message_id, title, start from events").fetchall()
        assert rows == [("<a@b>", "Sports day", "2026-09-20")]


def test_creates_parent_directory(tmp_path):
    with Store(tmp_path / "nested" / "state.db") as store:
        assert store.is_processed("x") is False


def test_kv_roundtrip(tmp_path):
    with Store(tmp_path / "state.db") as store:
        assert store.get_kv("offset") is None
        store.set_kv("offset", "42")
        store.set_kv("offset", "43")
        assert store.get_kv("offset") == "43"


def test_pending_facts_lifecycle(tmp_path):
    with Store(tmp_path / "state.db") as store:
        fid = store.add_pending_fact("Alex", "Class: 4B")
        assert isinstance(fid, int)
        store.set_fact_message(fid, 777)
        assert store.pending_fact(fid) == ("Alex", "Class: 4B", 777)
        store.resolve_fact(fid, "confirmed")
        assert store.pending_fact(fid) is None


def test_forget_processed_since(tmp_path):
    with Store(tmp_path / "state.db") as store:
        store.mark_processed("<a>", "old")
        store._conn.execute("update processed set processed_at='2026-09-01T00:00:00+00:00'")
        store._conn.commit()
        store.mark_processed("<b>", "new")
        removed = store.forget_processed_since("2026-09-05T00:00:00+00:00")
        assert removed == 1
        assert store.is_processed("<a>") and not store.is_processed("<b>")


def test_fact_status_lookup(tmp_path):
    with Store(tmp_path / "state.db") as store:
        assert store.fact_status("Alex", "Class: 4B") is None
        fid = store.add_pending_fact("Alex", "Class: 4B")
        assert store.fact_status("Alex", "class: 4b") == "pending"
        store.resolve_fact(fid, "confirmed")
        assert store.fact_status("Alex", "Class: 4B") == "confirmed"


from datetime import date

from school_compass.store import StoredEvent


def _ev(**kw):
    base = dict(message_id="<m>", title="Sports day", date=date(2026, 9, 20), start_time="09:30",
                end_time=None, location="Field", action="Return slip", action_due=date(2026, 9, 18),
                kids=("Alex", "Sam"), source="School", url="https://c")
    base.update(kw)
    return base


def test_record_event_rich_and_upcoming(tmp_path):
    with Store(tmp_path / "state.db") as store:
        store.record_event(**_ev())
        store.record_event(**_ev(title="Later", date=date(2026, 10, 30), action=None, action_due=None))
        store.record_event(**_ev(title="Past", date=date(2026, 9, 1)))
        rows = store.upcoming_events(date(2026, 9, 10), date(2026, 9, 24))
        assert [r.title for r in rows] == ["Sports day"]
        ev = rows[0]
        assert isinstance(ev, StoredEvent)
        assert ev.kids == ("Alex", "Sam") and ev.source == "School"
        assert ev.start_time == "09:30" and ev.action == "Return slip"
        assert ev.action_due == date(2026, 9, 18) and ev.url == "https://c"


def test_events_since_is_inclusive_and_in_date_order(tmp_path):
    with Store(tmp_path / "state.db") as store:
        store.record_event(**_ev(title="Later", date=date(2026, 10, 30)))
        store.record_event(**_ev(title="Past", date=date(2026, 9, 1)))
        store.record_event(**_ev())
        assert [r.title for r in store.events_since(date(2026, 9, 20))] == ["Sports day", "Later"]
        assert [r.title for r in store.events_since(date(2026, 9, 1))] == ["Past", "Sports day", "Later"]


def test_legacy_record_event_signature_still_works(tmp_path):
    with Store(tmp_path / "state.db") as store:
        store.record_event("<a@b>", "Sports day", "2026-09-20")
        rows = store._conn.execute("select message_id, title, start from events").fetchall()
        assert rows == [("<a@b>", "Sports day", "2026-09-20")]


def test_reminders_due_and_mark(tmp_path):
    with Store(tmp_path / "state.db") as store:
        store.record_event(**_ev())  # action due 18th -> remind on 17th
        store.record_event(**_ev(title="No action", action=None, action_due=None))
        store.record_event(**_ev(title="Action no due", action="Pay", action_due=None))  # event 20th -> remind 19th
        assert [e.title for e in store.reminders_due(date(2026, 9, 17))] == ["Sports day"]
        assert [e.title for e in store.reminders_due(date(2026, 9, 19))] == ["Action no due"]
        ev = store.reminders_due(date(2026, 9, 17))[0]
        store.mark_reminded(ev.id)
        assert store.reminders_due(date(2026, 9, 17)) == []


def test_reminders_due_catches_up_missed_days_but_not_past_deadlines(tmp_path):
    with Store(tmp_path / "state.db") as store:
        store.record_event(**_ev())  # due 18th
        assert [e.title for e in store.reminders_due(date(2026, 9, 18))] == ["Sports day"]
        assert store.reminders_due(date(2026, 9, 19)) == []


def test_similar_event_exists(tmp_path):
    with Store(tmp_path / "state.db") as store:
        store.record_event(**_ev(title="Sports Day 2026"))
        assert store.similar_event_exists(date(2026, 9, 20), ("Alex",), "Sports day") is True
        assert store.similar_event_exists(date(2026, 9, 20), ("Jo",), "Sports day") is False
        assert store.similar_event_exists(date(2026, 9, 21), ("Alex",), "Sports day") is False
        assert store.similar_event_exists(date(2026, 9, 20), ("Alex",), "Parents evening") is False
        assert store.similar_event_exists(date(2026, 9, 20), (), "sports day") is True


def test_similar_event_ignores_plurals(tmp_path):
    with Store(tmp_path / "state.db") as store:
        store.record_event(**_ev(title="Cub Challenge Days 2026"))
        assert store.similar_event_exists(date(2026, 9, 20), ("Alex",), "Cub Challenge Day 2026") is True
        assert store.similar_event_exists(date(2026, 9, 20), ("Alex",), "Cubs Challenge Day") is True


def test_migrates_old_events_table(tmp_path):
    import sqlite3
    path = tmp_path / "state.db"
    conn = sqlite3.connect(path)
    conn.executescript("""create table events (id integer primary key, message_id text not null,
        title text not null, start text not null, sent_at text not null);
        insert into events (message_id, title, start, sent_at) values ('<x>', 'Old', '2026-09-20T09:30', 'now');""")
    conn.commit(); conn.close()
    with Store(path) as store:
        rows = store.upcoming_events(date(2026, 9, 10), date(2026, 9, 30))
        assert [r.title for r in rows] == ["Old"]
        assert rows[0].date == date(2026, 9, 20) and rows[0].start_time == "09:30"
