from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit


class ConfigError(Exception):
    pass


def _parse_notifications(raw: str) -> tuple[str, ...]:
    from .notifications import CHANNELS, DEFAULT, LEGACY_CHANNELS

    raw = raw.strip()
    if not raw:
        return DEFAULT
    if raw.lower() == "none":
        return ()
    if raw.lower() == "all":
        return tuple(CHANNELS)
    chosen = tuple(c.strip().lower() for c in raw.split(",")
                   if c.strip() and c.strip().lower() not in LEGACY_CHANNELS)
    unknown = [c for c in chosen if c not in CHANNELS]
    if unknown:
        raise ConfigError(f"NOTIFICATIONS has unknown channel(s): {', '.join(unknown)}. "
                          f"Valid: {', '.join(CHANNELS)}, or none/all")
    return chosen


def _parse_domains(name: str, raw: str) -> tuple[str, ...]:
    domains: list[str] = []
    for item in raw.split(","):
        item = item.strip().lower()
        if not item:
            continue
        if "://" in item or any(c in item for c in "/*@") or any(c.isspace() for c in item):
            raise ConfigError(f"{name} entry {item!r} must be a bare domain such as example.com")
        domains.append(item)
    return tuple(domains)


def _parse_render_url(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        parts.port
    except ValueError:
        parts = None
    if (parts is None or parts.scheme not in ("http", "https") or not parts.hostname
            or "@" in parts.netloc or parts.path not in ("", "/") or parts.query or parts.fragment
            or any(c.isspace() for c in raw)):
        raise ConfigError(f"RENDER_URL {raw!r} must look like http://renderer:8080")
    return f"{parts.scheme}://{parts.netloc}"


@dataclass(frozen=True)
class Kid:
    name: str
    groups: tuple[str, ...]


def parse_kids(raw: str) -> tuple[Kid, ...]:
    kids: list[Kid] = []
    for entry in raw.split(";"):
        if not entry.strip():
            continue
        name, sep, groups_raw = entry.partition(":")
        groups = tuple(g.strip() for g in groups_raw.split(",") if g.strip())
        if not sep or not name.strip() or not groups:
            raise ConfigError(f"KIDS entry {entry.strip()!r} must look like 'Name: Group, Group'")
        kids.append(Kid(name.strip(), groups))
    return tuple(kids)


@dataclass(frozen=True)
class Config:
    email_user: str
    email_app_password: str
    email_labels: tuple[str, ...]
    audiences: tuple[str, ...]
    kids: tuple[Kid, ...]
    sources: tuple[str, ...]
    notifications: tuple[str, ...]
    link_domains: tuple[str, ...]
    fact_sender_domains: tuple[str, ...]
    notify_hour: int
    digest_weekday: int
    telegram_bot_token: str
    telegram_chat_id: str
    claude_model: str
    poll_interval_minutes: int
    lookback_days: int
    usage_threshold_percent: int
    data_dir: Path
    credentials_path: Path
    timezone: str
    render_url: str = ""
    render_domains: tuple[str, ...] = ()

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Config":
        def required(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                raise ConfigError(f"{name} is required")
            return value

        def integer(name: str, default: int) -> int:
            raw = env.get(name, "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError as exc:
                raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc

        def csv(name: str) -> tuple[str, ...]:
            return tuple(item.strip() for item in env.get(name, "").split(",") if item.strip())

        labels = csv("EMAIL_LABELS") or csv("EMAIL_LABEL") or ("School-Compass",)
        kids = parse_kids(env.get("KIDS", ""))
        notifications = _parse_notifications(env.get("NOTIFICATIONS", ""))
        if kids:
            audiences: tuple[str, ...] = ()
            for kid in kids:
                audiences += tuple(g for g in kid.groups if g not in audiences)
        else:
            audiences = csv("AUDIENCES")

        return cls(
            email_user=required("EMAIL_USER"),
            email_app_password=required("EMAIL_APP_PASSWORD"),
            email_labels=labels,
            audiences=audiences,
            kids=kids,
            sources=tuple(x.strip() for x in env.get("SOURCES", "").split(";") if x.strip()),
            notifications=notifications,
            link_domains=_parse_domains("LINK_DOMAINS", env.get("LINK_DOMAINS", "")),
            fact_sender_domains=_parse_domains("FACT_SENDER_DOMAINS", env.get("FACT_SENDER_DOMAINS", "")),
            notify_hour=integer("NOTIFY_HOUR", 7),
            digest_weekday=integer("DIGEST_WEEKDAY", 0),
            telegram_bot_token=required("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=required("TELEGRAM_CHAT_ID"),
            claude_model=env.get("CLAUDE_MODEL", "").strip() or "sonnet",
            poll_interval_minutes=integer("POLL_INTERVAL_MINUTES", 60),
            lookback_days=integer("LOOKBACK_DAYS", 7),
            usage_threshold_percent=integer("USAGE_THRESHOLD_PERCENT", 90),
            data_dir=Path(env.get("DATA_DIR", "").strip() or "/data"),
            credentials_path=Path(env.get("CREDENTIALS_PATH", "").strip() or "/creds/credentials.json"),
            timezone=env.get("TZ", "").strip() or "Europe/London",
            render_url=_parse_render_url(env.get("RENDER_URL", "")),
            render_domains=_parse_domains("RENDER_DOMAINS", env.get("RENDER_DOMAINS", "")),
        )
