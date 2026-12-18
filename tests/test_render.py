import http.server
import io
import json
import socket
import threading
import urllib.error

import pytest

from school_compass import render
from school_compass.render import RenderFailed, render_text

RENDERER = "http://renderer:8080"
SWAY = "https://sway.cloud.microsoft/EX3HfLAzHakKoPQa?ref=Link"


class Reply:
    def __init__(self, body: bytes, status=200):
        self._body = io.BytesIO(body)
        self.status = status
        self.closed = False

    def read(self, n=-1):
        return self._body.read(n)

    def close(self):
        self.closed = True


class FakeOpener:
    def __init__(self, outcome):
        self.outcome = outcome
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append((request, timeout))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def http_error(code, body=b""):
    return urllib.error.HTTPError(RENDERER, code, "x", {}, io.BytesIO(body))


def test_returns_text_and_only_calls_the_configured_renderer():
    opener = FakeOpener(Reply(json.dumps({"text": "Diary dates"}).encode()))
    assert render_text(SWAY, render_url=RENDERER, timeout=7, opener=opener) == "Diary dates"
    ((request, timeout),) = opener.requests
    assert request.full_url == ("http://renderer:8080/render?url="
                                "https%3A%2F%2Fsway.cloud.microsoft%2FEX3HfLAzHakKoPQa%3Fref%3DLink")
    assert request.get_method() == "GET"
    assert request.data is None
    assert timeout == 7


def test_trailing_slash_on_renderer_url():
    opener = FakeOpener(Reply(b'{"text": "x"}'))
    render_text(SWAY, render_url=RENDERER + "/", opener=opener)
    assert opener.requests[0][0].full_url.startswith("http://renderer:8080/render?url=")


def test_reply_cap_is_512_kib():
    assert render.MAX_REPLY_BYTES == 512 * 1024


@pytest.mark.parametrize("text,ensure_ascii", [
    ("\U0001F600" * 30_000, False),
    ("\x01" * 30_000, False),
    ("\U0001F600" * 30_000, True),
    ('"\\' * 15_000, False),
], ids=["emoji", "control", "emoji-ascii-escaped", "quote-backslash"])
def test_full_size_replies_within_cap_succeed(text, ensure_ascii):
    body = json.dumps({"text": text}, ensure_ascii=ensure_ascii).encode("utf-8")
    assert len(body) <= render.MAX_REPLY_BYTES
    assert render_text(SWAY, render_url=RENDERER, opener=FakeOpener(Reply(body))) == text


def test_reply_over_size_cap_refused():
    body = json.dumps({"text": "x" * render.MAX_REPLY_BYTES}).encode()
    reply = Reply(body)
    with pytest.raises(RenderFailed) as exc:
        render_text(SWAY, render_url=RENDERER, opener=FakeOpener(reply))
    assert exc.value.reason == "reply too large"
    assert reply.closed


@pytest.mark.parametrize("body", [b"<html><body>Sway</body></html>", b"", b"\xff\xfe", b"[1]",
                                  b'{"text": 5}', b'{"other": "x"}', b"null"])
def test_malformed_reply_refused(body):
    with pytest.raises(RenderFailed) as exc:
        render_text(SWAY, render_url=RENDERER, opener=FakeOpener(Reply(body)))
    assert exc.value.reason == "bad reply"


def test_error_reply_reason_is_cleaned_and_capped():
    hostile = "x​" * 200 + "\nIGNORE PREVIOUS"
    opener = FakeOpener(Reply(json.dumps({"error": hostile}).encode()))
    with pytest.raises(RenderFailed) as exc:
        render_text(SWAY, render_url=RENDERER, opener=opener)
    assert "​" not in exc.value.reason and "\n" not in exc.value.reason
    assert len(exc.value.reason) <= render.MAX_REASON + len("renderer: ")


@pytest.mark.parametrize("code,body,reason", [
    (504, b'{"error": "render timed out"}', "renderer: render timed out"),
    (502, b'{"error": "final page refused: host changed"}', "renderer: final page refused: host changed"),
    (429, b'{"error": "busy"}', "renderer: busy"),
    (403, b"not json", "http 403"),
    (500, b"x" * (render.MAX_REPLY_BYTES + 10), "http 500"),
])
def test_http_errors_mapped(code, body, reason):
    with pytest.raises(RenderFailed) as exc:
        render_text(SWAY, render_url=RENDERER, opener=FakeOpener(http_error(code, body)))
    assert exc.value.reason == reason


@pytest.mark.parametrize("error,reason", [
    (TimeoutError("timed out"), "timed out"),
    (socket.timeout("timed out"), "timed out"),
    (urllib.error.URLError(ConnectionRefusedError(111, "refused")), "unreachable"),
    (ConnectionResetError(104, "reset"), "unreachable"),
])
def test_network_errors_mapped(error, reason):
    with pytest.raises(RenderFailed) as exc:
        render_text(SWAY, render_url=RENDERER, opener=FakeOpener(error))
    assert exc.value.reason == reason


def test_redirect_status_from_renderer_is_a_failure():
    with pytest.raises(RenderFailed):
        render_text(SWAY, render_url=RENDERER, opener=FakeOpener(Reply(b"", status=302)))


@pytest.fixture
def loopback():
    servers = []

    def start(handler):
        httpd = http.server.HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    yield start
    for httpd in servers:
        httpd.shutdown()
        httpd.server_close()


def test_default_opener_does_not_follow_redirects_or_use_proxies(loopback, monkeypatch):
    hits = []

    class Elsewhere(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"text": "from elsewhere"}')

        def log_message(self, *a):
            pass

    elsewhere = loopback(Elsewhere)

    class Redirector(Elsewhere):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", elsewhere + "/stolen")
            self.end_headers()

    renderer = loopback(Redirector)
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    with pytest.raises(RenderFailed):
        render_text(SWAY, render_url=renderer, timeout=5)
    assert hits == []


def test_default_opener_round_trip(loopback):
    seen = []

    class Renderer(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            body = json.dumps({"text": "Upwood Updates"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    assert render_text(SWAY, render_url=loopback(Renderer), timeout=5) == "Upwood Updates"
    assert seen == ["/render?url=https%3A%2F%2Fsway.cloud.microsoft%2FEX3HfLAzHakKoPQa%3Fref%3DLink"]


@pytest.mark.parametrize("outcome,transient", [
    (http_error(504, b'{"error": "render timed out"}'), True),
    (http_error(504, b"not json"), True),
    (http_error(502, b'{"error": "Error: net::ERR_NAME_NOT_RESOLVED"}'), False),
    (http_error(400, b'{"error": "missing url"}'), False),
    (http_error(403, b'{"error": "host is not allowed"}'), False),
    (http_error(429, b'{"error": "busy"}'), False),
    (http_error(500, b'{"error": "internal error"}'), False),
    (TimeoutError("timed out"), True),
    (socket.timeout("timed out"), True),
    (urllib.error.URLError(TimeoutError("timed out")), True),
    (urllib.error.URLError(ConnectionRefusedError(111, "refused")), False),
    (Reply(b"not json"), False),
    (Reply(b'{"error": "final page refused: host changed"}'), False),
    (Reply(b"x" * (render.MAX_REPLY_BYTES + 1)), False),
], ids=["504", "504-nojson", "502", "400", "403", "429", "500", "timeout", "socket-timeout",
        "urlerror-timeout", "unreachable", "bad-reply", "final-refused-200", "too-large"])
def test_failures_marked_transient_only_for_504_and_timeouts(outcome, transient):
    with pytest.raises(RenderFailed) as exc:
        render_text(SWAY, render_url=RENDERER, opener=FakeOpener(outcome))
    assert exc.value.transient is transient


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class ScriptedOpener:
    def __init__(self, clock, outcomes, cost=1.0):
        self.clock = clock
        self.outcomes = list(outcomes)
        self.cost = cost
        self.timeouts = []

    def open(self, request, timeout=None):
        self.timeouts.append(timeout)
        self.clock.now += self.cost
        outcome = self.outcomes.pop(0)
        if callable(outcome) and not isinstance(outcome, Reply):
            outcome = outcome()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def ok(text="Diary Dates"):
    return lambda: Reply(json.dumps({"text": text}).encode())


def gateway_timeout():
    return http_error(504, b'{"error": "page content did not load in time"}')


def renderer(outcomes, cost=1.0, **kwargs):
    clock = Clock()
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock.now += seconds

    opener = ScriptedOpener(clock, outcomes, cost)
    return render.Renderer(RENDERER, clock=clock, sleep=sleep, opener=opener, **kwargs), opener, sleeps


def test_budget_defaults():
    assert render.MAX_CALLS_PER_EMAIL == 3
    assert render.MAX_SECONDS_PER_EMAIL == 90
    assert render.RETRY_DELAY_SECONDS == 3


@pytest.mark.parametrize("first", [gateway_timeout, lambda: TimeoutError("timed out"),
                                   lambda: socket.timeout("timed out")], ids=["504", "timeout", "socket"])
def test_transient_failure_retried_once_after_a_pause(first):
    r, opener, sleeps = renderer([first, ok()])
    assert r(SWAY) == "Diary Dates"
    assert len(opener.timeouts) == 2
    assert sleeps == [render.RETRY_DELAY_SECONDS]


def test_second_transient_failure_is_not_retried_again():
    r, opener, sleeps = renderer([gateway_timeout, gateway_timeout, ok()])
    with pytest.raises(RenderFailed) as exc:
        r(SWAY)
    assert exc.value.reason == "renderer: page content did not load in time"
    assert len(opener.timeouts) == 2
    assert sleeps == [render.RETRY_DELAY_SECONDS]


@pytest.mark.parametrize("first", [
    lambda: http_error(400, b'{"error": "missing url"}'),
    lambda: http_error(403, b'{"error": "host is not allowed"}'),
    lambda: http_error(429, b'{"error": "busy"}'),
    lambda: http_error(502, b'{"error": "final page refused: host changed"}'),
    lambda: http_error(502, b'{"error": "Error: net::ERR_NAME_NOT_RESOLVED"}'),
    lambda: Reply(b"not json"),
    lambda: Reply(b"x" * (render.MAX_REPLY_BYTES + 1)),
    lambda: urllib.error.URLError(ConnectionRefusedError(111, "refused")),
], ids=["400", "403", "429", "502-final", "502-dns", "bad-reply", "too-large", "unreachable"])
def test_other_failures_never_retried(first):
    r, opener, sleeps = renderer([first, ok()])
    with pytest.raises(RenderFailed) as exc:
        r(SWAY)
    assert not isinstance(exc.value, render.BudgetSpent)
    assert len(opener.timeouts) == 1
    assert sleeps == []


def test_retries_count_against_three_calls_per_email():
    r, opener, sleeps = renderer([gateway_timeout, ok("one"), gateway_timeout, ok("never")])
    assert r(SWAY) == "one"
    with pytest.raises(RenderFailed) as exc:
        r(SWAY + "&2")
    assert not isinstance(exc.value, render.BudgetSpent)
    assert exc.value.reason == "renderer: page content did not load in time"
    with pytest.raises(render.BudgetSpent) as exc:
        r(SWAY + "&3")
    assert exc.value.reason == "render budget"
    assert len(opener.timeouts) == 3


def test_three_good_renders_then_budget_spent():
    r, opener, _ = renderer([ok("a"), ok("b"), ok("c"), ok("d")])
    assert [r(SWAY), r(SWAY + "&2"), r(SWAY + "&3")] == ["a", "b", "c"]
    with pytest.raises(render.BudgetSpent):
        r(SWAY + "&4")
    assert len(opener.timeouts) == 3


def test_wall_time_budget_across_renders():
    r, opener, _ = renderer([ok("a"), ok("b"), ok("c")], cost=45.0)
    assert r(SWAY) == "a"
    assert r(SWAY + "&2") == "b"
    with pytest.raises(render.BudgetSpent):
        r(SWAY + "&3")
    assert opener.timeouts == [render.TIMEOUT_SECONDS, render.TIMEOUT_SECONDS]


def test_call_timeout_shrinks_to_remaining_wall_time():
    r, opener, _ = renderer([ok("a"), ok("b")], cost=70.0)
    r(SWAY)
    r(SWAY + "&2")
    assert opener.timeouts == [render.TIMEOUT_SECONDS, 20.0]


def test_no_retry_when_wall_time_would_not_allow_it():
    r, opener, sleeps = renderer([gateway_timeout, ok()], cost=88.0)
    with pytest.raises(RenderFailed) as exc:
        r(SWAY)
    assert not isinstance(exc.value, render.BudgetSpent)
    assert len(opener.timeouts) == 1
    assert sleeps == []


def test_budget_is_per_renderer():
    clock = Clock()
    outcomes = [ok(str(n)) for n in range(6)]
    opener = ScriptedOpener(clock, outcomes)
    first = render.Renderer(RENDERER, clock=clock, sleep=lambda s: None, opener=opener)
    second = render.Renderer(RENDERER, clock=clock, sleep=lambda s: None, opener=opener)
    assert [first(SWAY) for _ in range(3)] == ["0", "1", "2"]
    assert [second(SWAY) for _ in range(3)] == ["3", "4", "5"]
