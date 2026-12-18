import http.client
import json
import sys
import threading
import time

import pytest

from renderer import policy, server
from renderer.policy import Refused

HOSTS = ("sway.cloud.microsoft", "sway.static.microsoft")
SWAY = "https://sway.cloud.microsoft/EX3HfLAzHakKoPQa?ref=Link"


@pytest.fixture
def serve():
    started = []

    def _serve(worker):
        httpd = server.make_server(HOSTS, port=0, address="127.0.0.1", worker=worker)
        threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        started.append(httpd)
        return httpd

    yield _serve
    for httpd in started:
        httpd.shutdown()
        httpd.server_close()


def call(httpd, target, method="GET", body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
    conn.request(method, target, body=body, headers=headers or {})
    response = conn.getresponse()
    data = response.read()
    conn.close()
    return response.status, (json.loads(data) if data else None)


def q(url):
    from urllib.parse import quote
    return "/render?url=" + quote(url, safe="")


def test_render_returns_text_only(serve):
    calls = []

    def worker(url):
        calls.append(url)
        return "Newsletter text", {"evil.example": 2}

    status, body = call(serve(worker), q(SWAY))
    assert (status, body) == (200, {"text": "Newsletter text"})
    assert calls == [SWAY]


@pytest.mark.parametrize("url", ["https://example.com/", "http://sway.cloud.microsoft/",
                                 "https://169.254.169.254/", "https://u@sway.cloud.microsoft/",
                                 "https://sway.cloud.microsoft:8443/", "file:///etc/passwd"])
def test_server_allowlist_refuses_before_any_worker(serve, url):
    def worker(url):
        raise AssertionError("worker must not run")

    status, body = call(serve(worker), q(url))
    assert status == 403
    assert "error" in body and "text" not in body


@pytest.mark.parametrize("target,status", [("/", 404), ("/render", 400), ("/health", 404),
                                           ("/render?url=a&url=b", 400),
                                           ("/render?url=" + "a" * policy.MAX_REQUEST_TARGET, 400)],
                         ids=["root", "no-url", "health", "two-urls", "too-long"])
def test_bad_paths(serve, target, status):
    assert call(serve(lambda url: ("x", {})), target)[0] == status


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_other_methods_refused(serve, method):
    assert call(serve(lambda url: ("x", {})), q(SWAY), method=method)[0] == 405


def test_request_body_refused(serve):
    status, _ = call(serve(lambda url: ("x", {})), q(SWAY), body=b"x" * 10)
    assert status == 413


@pytest.mark.parametrize("reason,status", [
    ("render timed out", 504),
    ("page content did not load in time", 504),
    ("TimeoutError", 504),
    ("Error: net::ERR_TIMED_OUT", 504),
    ("Error: net::ERR_CONNECTION_RESET", 504),
    ("Error: net::ERR_CONNECTION_CLOSED", 504),
    ("final page refused: host changed", 502),
    ("Error: net::ERR_NAME_NOT_RESOLVED", 502),
    ("Error: net::ERR_BLOCKED_BY_CLIENT", 502),
    ("worker produced no result", 502),
    ("worker output too large", 502),
])
def test_worker_failure_is_an_error_reply(serve, reason, status):
    def worker(url):
        raise Refused(reason, {"x.example": 1})

    assert call(serve(worker), q(SWAY)) == (status, {"error": reason})


def test_empty_text_is_an_error_reply(serve):
    assert call(serve(lambda url: ("", {})), q(SWAY)) == (502, {"error": "empty text"})


def test_unexpected_worker_exception_is_generic(serve):
    def worker(url):
        raise RuntimeError("secret detail")

    assert call(serve(worker), q(SWAY)) == (500, {"error": "internal error"})


def test_one_render_at_a_time(serve):
    release = threading.Event()
    entered = threading.Event()

    def worker(url):
        entered.set()
        release.wait(5)
        return "done", {}

    httpd = serve(worker)
    results = []
    first = threading.Thread(target=lambda: results.append(call(httpd, q(SWAY))))
    first.start()
    assert entered.wait(5)
    assert call(httpd, q(SWAY))[0] == 429
    release.set()
    first.join(5)
    assert results == [(200, {"text": "done"})]
    assert call(httpd, q(SWAY))[0] == 200


@pytest.mark.parametrize("text", ["\U0001F600" * policy.TEXT_LIMIT, "\x01" * policy.TEXT_LIMIT,
                                  "é" * policy.TEXT_LIMIT], ids=["emoji", "control", "latin1"])
def test_full_size_reply_is_utf8_and_fits_the_bot_cap(serve, text):
    from school_compass import render as client

    httpd = serve(lambda url: (text, {}))
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
    conn.request("GET", q(SWAY))
    response = conn.getresponse()
    raw = response.read()
    conn.close()
    assert response.status == 200
    assert raw == json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
    assert len(raw) <= client.MAX_REPLY_BYTES
    renderer_url = f"http://127.0.0.1:{httpd.server_address[1]}"
    assert client.render_text(SWAY, render_url=renderer_url) == text


def test_run_worker_parses_json_and_caps():
    script = ("import json,sys;sys.stdout.write(json.dumps({'text': 'z' * %d, 'blocked': {'a.example': 1}}))"
              % (policy.TEXT_LIMIT + 5))
    text, blocked = server.run_worker(SWAY, command=[sys.executable, "-c", script])
    assert text == "z" * policy.TEXT_LIMIT
    assert blocked == {"a.example": 1}


def test_run_worker_garbage_output_refused():
    with pytest.raises(Refused):
        server.run_worker(SWAY, command=[sys.executable, "-c", "print('<html>not json')"])


def test_run_worker_hard_timeout_kills_process_group():
    script = ("import subprocess,sys,time;"
              "subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);time.sleep(60)")
    start = time.monotonic()
    with pytest.raises(Refused) as exc:
        server.run_worker(SWAY, timeout=1, command=[sys.executable, "-c", script])
    assert exc.value.reason == "render timed out"
    assert time.monotonic() - start < 10
