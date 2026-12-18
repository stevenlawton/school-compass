from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from urllib.parse import urlencode

BASE = "https://calendar.google.com/calendar/render"


@dataclass(frozen=True)
class CalendarEvent:
    title: str
    date: date
    start_time: time | None
    end_time: time | None
    location: str | None
    details: str


def build_google_calendar_url(event: CalendarEvent, timezone: str = "Europe/London") -> str:
    params: dict[str, str] = {
        "action": "TEMPLATE",
        "text": event.title,
        "dates": _dates(event),
        "ctz": timezone,
    }
    if event.details:
        params["details"] = event.details
    if event.location:
        params["location"] = event.location
    return f"{BASE}?{urlencode(params)}"


def _dates(event: CalendarEvent) -> str:
    if event.start_time is None:
        end = event.date + timedelta(days=1)
        return f"{event.date:%Y%m%d}/{end:%Y%m%d}"
    start = datetime.combine(event.date, event.start_time)
    if event.end_time is None:
        end = start + timedelta(hours=1)
    else:
        end = datetime.combine(event.date, event.end_time)
    return f"{start:%Y%m%dT%H%M%S}/{end:%Y%m%dT%H%M%S}"
