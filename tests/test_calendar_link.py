from datetime import date, time
from urllib.parse import parse_qs, urlparse

from school_compass.calendar_link import CalendarEvent, build_google_calendar_url


def _params(url: str) -> dict[str, str]:
    parsed = urlparse(url)
    assert parsed.scheme == "https"
    assert parsed.netloc == "calendar.google.com"
    assert parsed.path == "/calendar/render"
    return {k: v[0] for k, v in parse_qs(parsed.query).items()}


def test_timed_event_with_start_and_end():
    ev = CalendarEvent("Sports day", date(2026, 9, 20), time(9, 30), time(11, 0),
                       "School field", "Bring a hat")
    p = _params(build_google_calendar_url(ev))
    assert p["action"] == "TEMPLATE"
    assert p["text"] == "Sports day"
    assert p["dates"] == "20260920T093000/20260920T110000"
    assert p["ctz"] == "Europe/London"
    assert p["location"] == "School field"
    assert p["details"] == "Bring a hat"


def test_start_only_defaults_to_one_hour():
    ev = CalendarEvent("Parents evening", date(2026, 10, 1), time(16, 0), None, None, "")
    p = _params(build_google_calendar_url(ev))
    assert p["dates"] == "20261001T160000/20261001T170000"
    assert "location" not in p


def test_start_only_late_evening_rolls_over_midnight():
    ev = CalendarEvent("Disco", date(2026, 10, 1), time(23, 30), None, None, "")
    p = _params(build_google_calendar_url(ev))
    assert p["dates"] == "20261001T233000/20261002T003000"


def test_all_day_event_uses_exclusive_end_date():
    ev = CalendarEvent("Inset day", date(2026, 10, 30), None, None, None, "No school")
    p = _params(build_google_calendar_url(ev))
    assert p["dates"] == "20261030/20261031"


def test_special_characters_are_encoded():
    ev = CalendarEvent("Tea & cake: 50% off", date(2026, 9, 20), None, None,
                       "Hall #2", "Line one\nLine two")
    url = build_google_calendar_url(ev)
    assert "&cake" not in url.split("text=")[1].split("&")[0]
    p = _params(url)
    assert p["text"] == "Tea & cake: 50% off"
    assert p["location"] == "Hall #2"
    assert p["details"] == "Line one\nLine two"


def test_custom_timezone():
    ev = CalendarEvent("X", date(2026, 9, 20), time(9, 0), None, None, "")
    p = _params(build_google_calendar_url(ev, timezone="UTC"))
    assert p["ctz"] == "UTC"
