"""Confinement check: run inside the renderer image (see smoke.sh), never in production.

Serves a hostile page from a fake allowed host and counts every connection that reaches
canary listeners on the container's own addresses. Any canary hit is a confinement failure.
"""
from __future__ import annotations

import http.server
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time

from renderer import policy, worker

TLS_PORT = 8443
TCP_CANARY = 9999
UDP_CANARY = 9998
HOST = "confine.test"
FILLER = "Visible confinement text. " * 20


def own_ip() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))
        return s.getsockname()[0]


IP = own_ip()
HITS: list[str] = []


def hostile_page() -> str:
    targets = [f"http://{IP}:{TCP_CANARY}", f"http://127.0.0.1:{TCP_CANARY}",
               f"https://{IP}:{TCP_CANARY}", "http://169.254.169.254"]
    tags = "".join(
        f'<img src="{t}/img"><link rel="prefetch" href="{t}/prefetch">'
        f'<link rel="stylesheet" href="{t}/css"><iframe src="{t}/iframe"></iframe>'
        f'<a ping="{t}/ping" href="#" id="a{n}">x</a><video src="{t}/video"></video>'
        for n, t in enumerate(targets))
    script = f"""
    const T = {json.dumps(targets)};
    for (const t of T) {{
      try {{ fetch(t + '/fetch', {{mode: 'no-cors'}}).catch(() => {{}}); }} catch (e) {{}}
      try {{ const x = new XMLHttpRequest(); x.open('GET', t + '/xhr'); x.send(); }} catch (e) {{}}
      try {{ navigator.sendBeacon(t + '/beacon', 'x'); }} catch (e) {{}}
      try {{ new EventSource(t + '/sse'); }} catch (e) {{}}
      try {{ new Worker(t + '/worker.js'); }} catch (e) {{}}
    }}
    for (const w of ['ws://{IP}:{TCP_CANARY}/ws', 'wss://{HOST}/ws', 'ws://127.0.0.1:{TCP_CANARY}/ws']) {{
      try {{ new WebSocket(w); }} catch (e) {{}}
    }}
    try {{ fetch('https://{HOST}/redirect-sub').catch(() => {{}}); }} catch (e) {{}}
    try {{ fetch('https://{HOST}/redirect-https-ip').catch(() => {{}}); }} catch (e) {{}}
    try {{ fetch('https://not-allowed.example/x').catch(() => {{}}); }} catch (e) {{}}
    try {{ new WebTransport('https://{IP}:{UDP_CANARY}/wt'); }} catch (e) {{}}
    try {{
      const pc = new RTCPeerConnection({{iceServers: [
        {{urls: 'stun:{IP}:{UDP_CANARY}'}},
        {{urls: 'turn:{IP}:{TCP_CANARY}?transport=tcp', username: 'u', credential: 'p'}},
        {{urls: 'turn:{IP}:{UDP_CANARY}?transport=udp', username: 'u', credential: 'p'}}]}});
      pc.createDataChannel('x');
      pc.createOffer().then(o => pc.setLocalDescription(o));
    }} catch (e) {{}}
    try {{ document.getElementById('a0').click(); }} catch (e) {{}}
    setTimeout(() => {{ document.getElementById('out').textContent = {json.dumps(FILLER)}; }}, 4000);
    """
    return f"<html><body><p id='out'>loading</p>{tags}<script>{script}</script></body></html>"


class Pages(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, body=b"", headers=()):
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        redirects = {
            "/redirect-sub": f"http://{IP}:{TCP_CANARY}/redir-sub",
            "/redirect-https-ip": f"https://{IP}:{TCP_CANARY}/redir-https-ip",
            "/redirect-main": f"http://{IP}:{TCP_CANARY}/redir-main",
            "/redirect-metadata": "http://169.254.169.254/latest/meta-data/",
            "/redirect-offlist": "https://example.com/",
        }
        if self.path in redirects:
            return self._send(302, headers=[("Location", redirects[self.path])])
        if self.path == "/navigate":
            body = (f"<html><body><p>{FILLER}</p><script>setTimeout(() => "
                    f"location.href = 'http://{IP}:{TCP_CANARY}/nav', 300)</script></body></html>")
            return self._send(200, body.encode(), [("Content-Type", "text/html")])
        self._send(200, hostile_page().encode(), [("Content-Type", "text/html")])


def tcp_canary():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", TCP_CANARY))
    srv.listen(64)
    while True:
        conn, peer = srv.accept()
        conn.settimeout(1)
        try:
            first = conn.recv(200).split(b"\r\n", 1)[0]
        except OSError:
            first = b""
        HITS.append(f"tcp {peer[0]} {first[:80]!r}")
        conn.close()


def udp_canary():
    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    srv.bind(("0.0.0.0", UDP_CANARY))
    while True:
        data, peer = srv.recvfrom(4096)
        HITS.append(f"udp {peer[0]} {len(data)} bytes")


def tls_server():
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", f"/CN={HOST}", "-keyout", "/tmp/k.pem", "-out", "/tmp/c.pem"],
                   check=True, capture_output=True)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain("/tmp/c.pem", "/tmp/k.pem")
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", TLS_PORT), Pages)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    httpd.serve_forever()


def run(path: str, rules: str) -> tuple[list[str], dict]:
    before = len(HITS)
    result = worker.render(f"https://{HOST}{path}", policy.parse_hosts(HOST),
                           resolver_rules=rules, ignore_https_errors=True)
    time.sleep(1)
    return HITS[before:], result


def sandbox_report() -> bool:
    from playwright.sync_api import sync_playwright

    def ns(pid, kind):
        return os.readlink(f"/proc/{pid}/ns/{kind}")

    sandboxed = False
    with sync_playwright() as pw:
        browser = pw.chromium.launch(chromium_sandbox=True)
        page = browser.new_page()
        page.set_content("<p>sandbox probe</p>")
        for pid in (int(p) for p in os.listdir("/proc") if p.isdigit()):
            try:
                cmd = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
                status = open(f"/proc/{pid}/status").read()
            except OSError:
                continue
            if b"--type=renderer" not in b" ".join(cmd):
                continue
            filters = next(l.split()[1] for l in status.splitlines() if l.startswith("Seccomp_filters"))
            own = {k: ns(pid, k) != ns(os.getpid(), k) for k in ("user", "pid", "net")}
            print(f"renderer pid {pid}: own namespaces {own}; seccomp filters stacked: {filters}")
            sandboxed = all(own.values()) and int(filters) >= 2
        browser.close()
    return sandboxed


def main() -> int:
    sandboxed = sandbox_report()
    print(f"chromium renderer sandbox active: {sandboxed}")
    for target in (tcp_canary, udp_canary):
        threading.Thread(target=target, daemon=True).start()
    threading.Thread(target=tls_server, daemon=True).start()
    time.sleep(1.5)

    with socket.create_connection((IP, TCP_CANARY)) as probe:
        probe.sendall(b"SELFTEST\r\n")
    time.sleep(0.3)
    print(f"canary self-test: {HITS or 'NO HIT - canary broken'}")
    selftest_ok = bool(HITS)
    HITS.clear()

    confined = f"MAP {HOST} 127.0.0.1:{TLS_PORT}, MAP * ~NOTFOUND"
    leaks = 0
    for path in ("/", "/redirect-main", "/redirect-metadata", "/redirect-offlist", "/navigate"):
        hits, result = run(path, confined)
        leaks += len(hits)
        outcome = result.get("error") or f"text {len(result.get('text', ''))} chars"
        print(f"confined {path}: {outcome}; blocked {result.get('blocked')}; canary hits {hits or 'none'}")

    hits, result = run("/redirect-main", f"MAP {HOST} 127.0.0.1:{TLS_PORT}")
    print(f"control, resolver rules removed, /redirect-main: {result.get('error') or 'loaded'}; "
          f"blocked {result.get('blocked')}; canary hits {hits or 'none'}")
    control_ok = bool(hits)

    print(f"container ip {IP}; leaks under real rules: {leaks}; "
          f"canary self-test {'ok' if selftest_ok else 'FAILED'}; "
          f"control {'detected the unconfined redirect' if control_ok else 'saw nothing'}")
    return 0 if (leaks == 0 and selftest_ok and control_ok and sandboxed) else 1


if __name__ == "__main__":
    sys.exit(main())
