from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from renderer import policy

log = logging.getLogger("renderer")

PORT = 8080
HARD_TIMEOUT_SECONDS = 25
MAX_HEADER_COUNT = 30


def run_worker(url: str, *, timeout: float = HARD_TIMEOUT_SECONDS, command=None) -> tuple[str, dict[str, int]]:
    argv = command or [sys.executable, "-m", "renderer.worker", url]
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        raise policy.Refused("render timed out") from None
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        proc.wait()
        if proc.stdout:
            proc.stdout.close()
    return policy.parse_worker_output(out)


class Handler(BaseHTTPRequestHandler):
    server_version = "renderer"
    sys_version = ""
    timeout = 10
    hosts: tuple[str, ...] = ()
    worker = staticmethod(run_worker)
    busy = threading.Lock()

    def _reply(self, status: int, body: dict) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def log_request(self, code="-", size="-") -> None:
        pass

    def do_GET(self) -> None:
        if len(self.headers) > MAX_HEADER_COUNT:
            return self._reply(431, {"error": "too many headers"})
        if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Length", "0") != "0":
            return self._reply(413, {"error": "request body not accepted"})
        try:
            url = policy.parse_request_path(self.path)
        except policy.Refused as exc:
            return self._reply(404 if exc.reason == "not found" else 400, {"error": exc.reason})
        try:
            host = policy.check_url(url, self.hosts)
        except policy.Refused as exc:
            log.info("refused %s: %s", policy.host_of(url), exc.reason)
            return self._reply(403, {"error": exc.reason})
        if not self.busy.acquire(blocking=False):
            return self._reply(429, {"error": "busy"})
        try:
            text, blocked = self.worker(url)
        except policy.Refused as exc:
            log.info("render %s failed: %s; blocked %s", host, exc.reason, exc.blocked)
            return self._reply(504 if policy.is_transient(exc.reason) else 502, {"error": exc.reason})
        except Exception as exc:
            log.warning("render %s error: %s", host, type(exc).__name__)
            return self._reply(500, {"error": "internal error"})
        finally:
            self.busy.release()
        log.info("render %s ok: %d chars; blocked %s", host, len(text), blocked)
        if not text:
            return self._reply(502, {"error": "empty text"})
        return self._reply(200, {"text": text})

    def _refuse_method(self) -> None:
        self._reply(405, {"error": "method not allowed"})

    do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _refuse_method


def make_server(hosts: tuple[str, ...], port: int = PORT, address: str = "0.0.0.0",
                worker=run_worker) -> ThreadingHTTPServer:
    handler = type("ConfiguredHandler", (Handler,), {"hosts": hosts, "worker": staticmethod(worker),
                                                     "busy": threading.Lock()})
    server = ThreadingHTTPServer((address, port), handler)
    server.daemon_threads = True
    return server


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(message)s")
    hosts = policy.parse_hosts(os.environ.get("RENDER_HOSTS", ""))
    if not hosts:
        log.warning("RENDER_HOSTS is empty: every request will be refused")
    log.info("renderer listening on %d for %s", PORT, ", ".join(hosts) or "(nothing)")
    make_server(hosts).serve_forever()


if __name__ == "__main__":
    main()
