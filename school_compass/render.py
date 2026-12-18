from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from urllib.parse import quote

from school_compass.textsafe import header_text

MAX_REPLY_BYTES = 512 * 1024
MAX_REASON = 80
TIMEOUT_SECONDS = 40
RETRY_DELAY_SECONDS = 3
MAX_CALLS_PER_EMAIL = 3
MAX_SECONDS_PER_EMAIL = 90
BUDGET_REASON = "render budget"


class RenderFailed(Exception):
    def __init__(self, reason: str, transient: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.transient = transient


class BudgetSpent(RenderFailed):
    def __init__(self) -> None:
        super().__init__(BUDGET_REASON)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _read_capped(reply) -> bytes | None:
    try:
        body = reply.read(MAX_REPLY_BYTES + 1)
    finally:
        reply.close()
    return None if len(body) > MAX_REPLY_BYTES else body


def _parse(body: bytes | None) -> dict | None:
    if not body:
        return None
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _renderer_error(data: dict | None) -> str | None:
    if data is not None and isinstance(data.get("error"), str):
        return "renderer: " + header_text(data["error"])[:MAX_REASON]
    return None


def render_text(url: str, *, render_url: str, timeout: float = TIMEOUT_SECONDS, opener=None) -> str:
    endpoint = f"{render_url.rstrip('/')}/render?url={quote(url, safe='')}"
    request = urllib.request.Request(endpoint, method="GET", headers={"Accept": "application/json"})
    try:
        reply = (opener or _opener()).open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        try:
            data = _parse(_read_capped(exc))
        except OSError:
            data = None
        raise RenderFailed(_renderer_error(data) or f"http {exc.code}", transient=exc.code == 504) from None
    except TimeoutError:
        raise RenderFailed("timed out", transient=True) from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise RenderFailed("timed out", transient=True) from None
        raise RenderFailed("unreachable") from None
    except OSError:
        raise RenderFailed("unreachable") from None

    status = getattr(reply, "status", 200)
    try:
        body = _read_capped(reply)
    except TimeoutError:
        raise RenderFailed("timed out", transient=True) from None
    except OSError:
        raise RenderFailed("unreachable") from None
    if body is None:
        raise RenderFailed("reply too large")
    if status != 200:
        raise RenderFailed(f"http {status}")
    data = _parse(body)
    error = _renderer_error(data)
    if error:
        raise RenderFailed(error)
    if data is None or not isinstance(data.get("text"), str):
        raise RenderFailed("bad reply")
    return data["text"]


class Renderer:
    def __init__(self, render_url: str, *, max_calls: int = MAX_CALLS_PER_EMAIL,
                 max_seconds: float = MAX_SECONDS_PER_EMAIL, retry_delay: float = RETRY_DELAY_SECONDS,
                 clock=time.monotonic, sleep=time.sleep, opener=None):
        self.render_url = render_url
        self._max_calls = max_calls
        self._max_seconds = max_seconds
        self._retry_delay = retry_delay
        self._clock = clock
        self._sleep = sleep
        self._opener = opener
        self._calls = 0
        self._spent = 0.0

    def _remaining(self) -> float:
        return self._max_seconds - self._spent

    def _attempt(self, url: str) -> str:
        remaining = self._remaining()
        if self._calls >= self._max_calls or remaining <= 0:
            raise BudgetSpent()
        self._calls += 1
        started = self._clock()
        try:
            return render_text(url, render_url=self.render_url, timeout=min(TIMEOUT_SECONDS, remaining),
                               opener=self._opener)
        finally:
            self._spent += self._clock() - started

    def __call__(self, url: str) -> str:
        try:
            return self._attempt(url)
        except BudgetSpent:
            raise
        except RenderFailed as exc:
            if (not exc.transient or self._calls >= self._max_calls
                    or self._remaining() <= self._retry_delay):
                raise
        started = self._clock()
        self._sleep(self._retry_delay)
        self._spent += self._clock() - started
        return self._attempt(url)
