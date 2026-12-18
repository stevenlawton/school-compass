from __future__ import annotations

from .config import Config
from .store import Store

CHANNELS = ("emails", "digest", "reminders", "system", "manual")
LEGACY_CHANNELS = ("facts",)
OPTIONAL_CHANNELS = tuple(c for c in CHANNELS if c != "manual")
DEFAULT = ("emails", "manual")
KV_KEY = "notifications"


class Notifications:
    """Which kinds of message the bot is allowed to send.

    `manual` (replies to commands the user typed) is always on: silencing it would leave
    commands with no visible response.
    """

    def __init__(self, config: Config, store: Store) -> None:
        self._config = config
        self._store = store

    def _allowed(self) -> set[str]:
        override = self._store.get_kv(KV_KEY)
        if override is not None:
            return {c for c in override.split(",") if c in CHANNELS}
        return set(self._config.notifications)

    def enabled(self, channel: str) -> bool:
        if channel == "manual":
            return True
        return channel in self._allowed()

    def set(self, channel: str, on: bool) -> None:
        if channel not in CHANNELS:
            raise ValueError(f"unknown channel {channel!r}")
        allowed = self._allowed()
        allowed.add(channel) if on else allowed.discard(channel)
        self._store.set_kv(KV_KEY, ",".join(sorted(allowed)))

    def describe(self) -> str:
        return "\n".join(f"{c}: {'on' if self.enabled(c) else 'off'}" for c in OPTIONAL_CHANNELS)
