from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from .store import Store
from .telegram import Telegram

log = logging.getLogger(__name__)

OFFSET_KEY = "telegram_offset"
ERROR_BACKOFF_SECONDS = 10


class Receiver:
    def __init__(self, telegram: Telegram, handler: Callable[[dict], None], store: Store,
                 stop: threading.Event, sleep: Callable[[float], None] = time.sleep) -> None:
        self._telegram = telegram
        self._handler = handler
        self._store = store
        self._stop = stop
        self._sleep = sleep

    def run(self) -> None:
        stored = self._store.get_kv(OFFSET_KEY)
        offset: int | None = int(stored) if stored else None
        while not self._stop.is_set():
            try:
                updates = self._telegram.get_updates(offset, timeout=30)
            except StopIteration:
                raise
            except Exception as exc:
                log.warning("getUpdates failed: %s", exc)
                self._sleep(ERROR_BACKOFF_SECONDS)
                continue
            for update in updates:
                try:
                    self._handler(update)
                except Exception as exc:
                    log.error("update handler failed: %s", exc, exc_info=True)
                offset = int(update["update_id"]) + 1
                self._store.set_kv(OFFSET_KEY, str(offset))
