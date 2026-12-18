from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

SCHEMA = """
create table if not exists processed (
    message_id text primary key,
    processed_at text not null,
    subject text not null
);
create table if not exists events (
    id integer primary key,
    message_id text not null,
    title text not null,
    start text not null,
    sent_at text not null
);
create table if not exists kv (
    key text primary key,
    value text not null
);
create table if not exists pending_facts (
    id integer primary key,
    about text not null,
    fact text not null,
    telegram_message_id integer,
    status text not null default 'pending',
    created_at text not null
);
"""


EVENT_COLUMNS = {
    "date": "text", "start_time": "text", "end_time": "text", "location": "text",
    "action": "text", "action_due": "text", "kids": "text not null default ''",
    "source": "text", "url": "text", "reminded": "integer not null default 0",
}


@dataclass(frozen=True)
class StoredEvent:
    id: int
    message_id: str
    title: str
    date: date
    start_time: str | None
    end_time: str | None
    location: str | None
    action: str | None
    action_due: date | None
    kids: tuple[str, ...]
    source: str | None
    url: str | None

    @property
    def reminder_date(self) -> date:
        from datetime import timedelta
        anchor = self.action_due or self.date
        return anchor - timedelta(days=1)


def _singular(word: str) -> str:
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def _title_words(title: str) -> set[str]:
    return {_singular(w) for w in re.findall(r"[a-z0-9]+", title.lower())
            if len(w) > 2 and not w.isdigit()}


def titles_similar(a: str, b: str) -> bool:
    wa, wb = _title_words(a), _title_words(b)
    if not wa or not wb:
        return a.strip().lower() == b.strip().lower()
    if wa <= wb or wb <= wa:
        return True
    return len(wa & wb) / len(wa | wb) >= 0.6


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path)
        self._conn.executescript(SCHEMA)
        self._migrate_events()

    def _migrate_events(self) -> None:
        existing = {row[1] for row in self._conn.execute("pragma table_info(events)")}
        for name, decl in EVENT_COLUMNS.items():
            if name not in existing:
                self._conn.execute(f"alter table events add column {name} {decl}")
        self._conn.execute(
            "update events set date = substr(start, 1, 10) where date is null and length(start) >= 10")
        self._conn.execute(
            "update events set start_time = substr(start, 12, 5) where start_time is null and length(start) = 16")
        self._conn.commit()

    def is_processed(self, message_id: str) -> bool:
        row = self._conn.execute(
            "select 1 from processed where message_id = ?", (message_id,)
        ).fetchone()
        return row is not None

    def mark_processed(self, message_id: str, subject: str) -> None:
        self._conn.execute(
            "insert or ignore into processed (message_id, processed_at, subject) values (?, ?, ?)",
            (message_id, _now(), subject),
        )
        self._conn.commit()

    def record_event(self, message_id: str, title: str, start: str | None = None, *,
                     date: date | None = None, start_time: str | None = None,
                     end_time: str | None = None, location: str | None = None,
                     action: str | None = None, action_due: date | None = None,
                     kids: tuple[str, ...] = (), source: str | None = None,
                     url: str | None = None) -> int:
        if date is not None:
            start = date.isoformat() + (f"T{start_time}" if start_time else "")
        elif start:
            date = _date_from_start(start)
            start_time = start[11:16] if len(start) == 16 else None
        cur = self._conn.execute(
            "insert into events (message_id, title, start, sent_at, date, start_time, end_time, "
            "location, action, action_due, kids, source, url) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (message_id, title, start or "", _now(), date.isoformat() if date else None, start_time,
             end_time, location, action, action_due.isoformat() if action_due else None,
             ",".join(kids), source, url),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def upcoming_events(self, start: date, end: date) -> list[StoredEvent]:
        rows = self._conn.execute(
            "select * from events where date >= ? and date <= ? order by date, start_time, id",
            (start.isoformat(), end.isoformat()),
        )
        return [self._row_to_event(r, rows.description) for r in rows.fetchall()]

    def events_since(self, start: date) -> list[StoredEvent]:
        rows = self._conn.execute(
            "select * from events where date >= ? order by date, start_time, id",
            (start.isoformat(),),
        )
        return [self._row_to_event(r, rows.description) for r in rows.fetchall()]

    def reminders_due(self, today: date) -> list[StoredEvent]:
        rows = self._conn.execute(
            "select * from events where reminded = 0 and action is not null and action != '' "
            "and date >= ? order by date, id", (today.isoformat(),))
        events = [self._row_to_event(r, rows.description) for r in rows.fetchall()]
        due = []
        for e in events:
            deadline = e.action_due or e.date
            if e.reminder_date <= today <= deadline:
                due.append(e)
        return due

    def mark_reminded(self, event_id: int) -> None:
        self._conn.execute("update events set reminded = 1 where id = ?", (event_id,))
        self._conn.commit()

    def similar_event_exists(self, on: date, kids: tuple[str, ...], title: str) -> bool:
        rows = self._conn.execute("select title, kids from events where date = ?", (on.isoformat(),))
        for existing_title, existing_kids in rows.fetchall():
            stored = set(existing_kids.split(",")) - {""}
            if kids and stored and not (set(kids) & stored):
                continue
            if titles_similar(title, existing_title):
                return True
        return False

    @staticmethod
    def _row_to_event(row, description) -> StoredEvent:
        d = {col[0]: val for col, val in zip(description, row)}
        return StoredEvent(
            id=int(d["id"]), message_id=d["message_id"], title=d["title"],
            date=date.fromisoformat(d["date"]) if d.get("date") else _date_from_start(d["start"]),
            start_time=d.get("start_time") or None, end_time=d.get("end_time") or None,
            location=d.get("location") or None, action=d.get("action") or None,
            action_due=date.fromisoformat(d["action_due"]) if d.get("action_due") else None,
            kids=tuple(k for k in (d.get("kids") or "").split(",") if k),
            source=d.get("source") or None, url=d.get("url") or None,
        )

    def get_kv(self, key: str) -> str | None:
        row = self._conn.execute("select value from kv where key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_kv(self, key: str, value: str) -> None:
        self._conn.execute("insert or replace into kv (key, value) values (?, ?)", (key, value))
        self._conn.commit()

    def add_pending_fact(self, about: str, fact: str) -> int:
        cur = self._conn.execute(
            "insert into pending_facts (about, fact, created_at) values (?, ?, ?)",
            (about, fact, _now()),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def set_fact_message(self, fact_id: int, telegram_message_id: int) -> None:
        self._conn.execute("update pending_facts set telegram_message_id = ? where id = ?",
                           (telegram_message_id, fact_id))
        self._conn.commit()

    def pending_fact(self, fact_id: int) -> tuple[str, str, int | None] | None:
        row = self._conn.execute(
            "select about, fact, telegram_message_id from pending_facts where id = ? and status = 'pending'",
            (fact_id,),
        ).fetchone()
        return (row[0], row[1], row[2]) if row else None

    def fact_status(self, about: str, fact: str) -> str | None:
        row = self._conn.execute(
            "select status from pending_facts where about = ? and lower(fact) = lower(?) "
            "order by id desc limit 1",
            (about, fact),
        ).fetchone()
        return row[0] if row else None

    def resolve_fact(self, fact_id: int, status: str) -> None:
        self._conn.execute("update pending_facts set status = ? where id = ?", (status, fact_id))
        self._conn.commit()

    def forget_processed_since(self, iso_timestamp: str) -> int:
        cur = self._conn.execute("delete from processed where processed_at >= ?", (iso_timestamp,))
        self._conn.commit()
        return cur.rowcount

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _date_from_start(start: str) -> date:
    return date.fromisoformat(start[:10])


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
