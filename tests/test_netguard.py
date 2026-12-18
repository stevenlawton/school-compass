import gzip
import socket
import ssl

import pytest

from school_compass import netguard
from school_compass.netguard import (
    MAX_BYTES,
    MAX_REDIRECTS,
    TIMEOUT_SECONDS,
    USER_AGENT,
    Blocked,
    FetchFailed,
    check_url,
    fetch,
    host_allowed,
    ip_is_public,
    resolve_public,
)

ALLOWED = ("smore.com", "school.example")


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeSock:
    def __init__(self, response, *, max_chunk=65536, clock=None, step=0.0, error=None):
        self._data = response
        self._pos = 0
        self.max_chunk = max_chunk
        self.clock = clock
        self.step = step
        self.error = error
        self.sent = bytearray()
        self.timeouts = []
        self.closed = False

    def settimeout(self, value):
        self.timeouts.append(value)

    def sendall(self, data):
        if self.closed:
            raise OSError(9, "Bad file descriptor")
        self.sent += data

    def recv_into(self, buf, nbytes=0):
        if self.closed:
            raise OSError(9, "Bad file descriptor")
        if self.error is not None:
            raise self.error
        if self.clock is not None:
            self.clock.now += self.step
        n = min(nbytes or len(buf), self.max_chunk, len(self._data) - self._pos)
        buf[:n] = self._data[self._pos:self._pos + n]
        self._pos += n
        return n

    def close(self):
        self.closed = True


def resolver_for(table):
    calls = []

    def resolve(host, port, *args, **kwargs):
        calls.append(host)
        if host not in table:
            raise socket.gaierror("no such host")
        out = []
        for ip in table[host]:
            family = socket.AF_INET6 if ":" in ip else socket.AF_INET
            sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
            out.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
        return out

    resolve.calls = calls
    return resolve


def connector_for(responses, **sock_kwargs):
    calls = []
    socks = []

    def connect(ip, port, host, timeout):
        calls.append((ip, port, host, timeout))
        sock = FakeSock(responses[ip], **sock_kwargs)
        socks.append(sock)
        return sock

    connect.calls = calls
    connect.socks = socks
    return connect


def http_response(status=200, body=b"hello", headers=None, reason="OK"):
    lines = [f"HTTP/1.1 {status} {reason}"]
    hdrs = {"Content-Length": str(len(body))} if headers is None else headers
    for name, value in hdrs.items():
        lines.append(f"{name}: {value}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def redirect(location, status=302):
    return http_response(status, b"", {"Location": location, "Content-Length": "0"}, reason="Found")


def chunked(body, size=7):
    out = b""
    for i in range(0, len(body), size):
        part = body[i:i + size]
        out += f"{len(part):x}\r\n".encode() + part + b"\r\n"
    return out + b"0\r\n\r\n"


def test_constants():
    assert MAX_BYTES == 5_000_000
    assert TIMEOUT_SECONDS == 15
    assert MAX_REDIRECTS == 3
    assert USER_AGENT


def test_host_allowed_exact_and_subdomain():
    assert host_allowed("smore.com", ALLOWED)
    assert host_allowed("www.smore.com", ALLOWED)
    assert host_allowed("a.b.smore.com", ALLOWED)
    assert host_allowed("SMORE.COM", ALLOWED)
    assert host_allowed("smore.com.", ALLOWED)
    assert host_allowed("www.smore.com", ("SMORE.com.",))


def test_host_allowed_rejects_lookalikes():
    assert not host_allowed("smore.com.evil.example", ALLOWED)
    assert not host_allowed("evilsmore.com", ALLOWED)
    assert not host_allowed("smore.co", ALLOWED)
    assert not host_allowed("com", ALLOWED)
    assert not host_allowed("", ALLOWED)
    assert not host_allowed(".smore.com", ALLOWED)
    assert not host_allowed("smore.com", ())
    assert not host_allowed("smore.com", ("",))


def test_check_url_accepts_and_normalises():
    assert check_url("https://smore.com/a/b?x=1#frag", ALLOWED) == ("smore.com", "/a/b?x=1")
    assert check_url("https://WWW.Smore.COM.", ALLOWED) == ("www.smore.com", "/")
    assert check_url("https://smore.com:443/p", ALLOWED) == ("smore.com", "/p")
    assert check_url("HTTPS://smore.com/p", ALLOWED) == ("smore.com", "/p")


def test_check_url_quotes_non_ascii_path():
    host, path = check_url("https://smore.com/café?q=é", ALLOWED)
    assert path == "/caf%C3%A9?q=%C3%A9"


@pytest.mark.parametrize(
    "url",
    [
        "http://smore.com/",
        "ftp://smore.com/",
        "//smore.com/",
        "smore.com",
        "https://evil@smore.com/",
        "https://user:pw@smore.com/",
        "https://smore.com@evil.example/",
        "https://smore.com:8443/",
        "https://smore.com:80/",
        "https://smore.com:0443x/",
        "https://evil.example/",
        "https://smore.com.evil.example/",
        "https://evilsmore.com/",
        "https://smore.com\\@evil.example/",
        "https://smore.com/\r\nX-Injected: 1",
        "https://smore.com/ space",
        "https://smore.com\t/",
        "https:///path",
        "https://sm%6Fre.com/",
        "https://smöre.com/",
        "https://xn--smre-zra.com/",
    ],
)
def test_check_url_rejects_http_userinfo_and_port(url):
    with pytest.raises(Blocked) as exc:
        check_url(url, ALLOWED)
    assert exc.value.reason


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1/",
        "https://169.254.169.254/latest/meta-data/",
        "https://[::1]/",
        "https://[fd00:ec2::254]/",
        "https://8.8.8.8/",
        "https://2130706433/",
        "https://0x7f000001/",
        "https://017700000001/",
        "https://127.1/",
        "https://0x7f.0.0.1/",
    ],
)
def test_check_url_rejects_ip_literal_hosts_even_if_allowlisted(url):
    allowed = ALLOWED + ("127.0.0.1", "8.8.8.8", "2130706433", "1", "0x7f000001", "017700000001")
    with pytest.raises(Blocked):
        check_url(url, allowed)


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",
        "127.8.9.10",
        "10.0.0.1",
        "172.16.5.4",
        "192.168.1.1",
        "169.254.169.254",
        "169.254.170.2",
        "100.64.0.1",
        "100.100.100.200",
        "168.63.129.16",
        "192.0.0.192",
        "0.0.0.0",
        "224.0.0.1",
        "255.255.255.255",
        "240.0.0.1",
        "::1",
        "::",
        "fe80::1",
        "fe80::1%eth0",
        "fd00:ec2::254",
        "fc00::1",
        "fec0::1",
        "feff::1",
        "ff02::1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "::ffff:10.0.0.1",
        "::127.0.0.1",
        "2002:7f00:0001::1",
        "2002:a9fe:a9fe::1",
        "2001:0000:4136:e378:8000:63bf:3fff:fdd2",
        "64:ff9b::127.0.0.1",
        "64:ff9b::a9fe:a9fe",
        "64:ff9b:1::a00:1",
        "2001:db8::1",
        "not-an-ip",
        "",
    ],
)
def test_ip_is_public_rejects_loopback_private_linklocal_metadata_ipv6_and_ipv4_mapped(ip):
    assert ip_is_public(ip) is False


@pytest.mark.parametrize(
    "ip", ["93.184.216.34", "8.8.8.8", "2606:4700::1111", "::ffff:8.8.8.8", "64:ff9b::808:808"]
)
def test_ip_is_public_accepts_public(ip):
    assert ip_is_public(ip) is True


def test_resolve_returns_first_public():
    resolver = resolver_for({"smore.com": ["93.184.216.34", "93.184.216.35"]})
    assert resolve_public("smore.com", resolver) == "93.184.216.34"


def test_resolve_rejects_when_any_answer_private():
    resolver = resolver_for({"smore.com": ["93.184.216.34", "10.0.0.5"]})
    with pytest.raises(Blocked):
        resolve_public("smore.com", resolver)


def test_resolve_rejects_ipv6_answer_mix():
    resolver = resolver_for({"smore.com": ["93.184.216.34", "2606:4700::1111", "::ffff:127.0.0.1"]})
    with pytest.raises(Blocked):
        resolve_public("smore.com", resolver)


def test_resolve_accepts_public_ipv6():
    resolver = resolver_for({"smore.com": ["2606:4700::1111"]})
    assert resolve_public("smore.com", resolver) == "2606:4700::1111"


def test_resolve_failure_and_empty_answer_raise_fetchfailed():
    with pytest.raises(FetchFailed):
        resolve_public("smore.com", resolver_for({}))
    with pytest.raises(FetchFailed):
        resolve_public("smore.com", resolver_for({"smore.com": []}))


def test_fetch_connects_to_pinned_ip_not_hostname():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    connect = connector_for({"93.184.216.34": http_response(body=b"<p>hi</p>")})

    final_url, body = fetch("https://smore.com/page?x=1", ALLOWED, resolver=resolver, connect=connect)

    assert (final_url, body) == ("https://smore.com/page?x=1", b"<p>hi</p>")
    assert resolver.calls == ["smore.com"]
    ip, port, host, timeout = connect.calls[0]
    assert (ip, port, host) == ("93.184.216.34", 443, "smore.com")
    assert 0 < timeout <= TIMEOUT_SECONDS
    sent = bytes(connect.socks[0].sent)
    assert sent.startswith(b"GET /page?x=1 HTTP/1.1\r\n")
    assert b"\r\nHost: smore.com\r\n" in sent
    assert connect.socks[0].closed


def test_fetch_resolves_each_hop_once_and_returns_final_url():
    resolver = resolver_for({"smore.com": ["93.184.216.34"], "www.smore.com": ["93.184.216.35"]})
    connect = connector_for({
        "93.184.216.34": redirect("https://www.smore.com/next"),
        "93.184.216.35": http_response(body=b"done"),
    })

    assert fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect) == (
        "https://www.smore.com/next",
        b"done",
    )
    assert [c[0] for c in connect.calls] == ["93.184.216.34", "93.184.216.35"]
    assert [c[2] for c in connect.calls] == ["smore.com", "www.smore.com"]


def test_fetch_relative_redirect():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    responses = iter([redirect("/b", 301), http_response(body=b"ok")])

    def connect(ip, port, host, timeout):
        return FakeSock(next(responses))

    assert fetch("https://smore.com/a", ALLOWED, resolver=resolver, connect=connect) == (
        "https://smore.com/b",
        b"ok",
    )


def test_fetch_rejects_disallowed_start_without_network():
    resolver = resolver_for({})
    connect = connector_for({})
    with pytest.raises(Blocked):
        fetch("https://evil.example/", ALLOWED, resolver=resolver, connect=connect)
    assert resolver.calls == [] and connect.calls == []


def test_fetch_blocks_when_resolves_private_without_connecting():
    resolver = resolver_for({"smore.com": ["10.0.0.5"]})
    connect = connector_for({})
    with pytest.raises(Blocked):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)
    assert connect.calls == []


@pytest.mark.parametrize(
    "location",
    [
        "https://169.254.169.254/latest/meta-data/",
        "https://[fd00:ec2::254]/",
        "https://[::ffff:169.254.169.254]/",
        "https://2852039166/",
        "http://169.254.169.254/",
    ],
)
def test_fetch_redirect_to_metadata_ip_blocked(location):
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    connect = connector_for({"93.184.216.34": redirect(location)})
    with pytest.raises(Blocked):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)
    assert len(connect.calls) == 1


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example/",
        "https://smore.com.evil.example/",
        "https://smore.com@evil.example/",
        "http://smore.com/",
        "https://smore.com:8443/",
    ],
)
def test_fetch_redirect_to_non_allowlisted_host_blocked(location):
    resolver = resolver_for({"smore.com": ["93.184.216.34"], "evil.example": ["93.184.216.99"]})
    connect = connector_for({"93.184.216.34": redirect(location)})
    with pytest.raises(Blocked):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)
    assert len(connect.calls) == 1


def test_fetch_redirect_to_allowed_host_resolving_private_blocked():
    resolver = resolver_for({"smore.com": ["93.184.216.34"], "internal.smore.com": ["127.0.0.1"]})
    connect = connector_for({"93.184.216.34": redirect("https://internal.smore.com/")})
    with pytest.raises(Blocked):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)
    assert len(connect.calls) == 1


def test_fetch_redirect_limit():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    count = []

    def connect(ip, port, host, timeout):
        count.append(1)
        return FakeSock(redirect(f"/hop{len(count)}"))

    with pytest.raises(FetchFailed):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)
    assert len(count) == MAX_REDIRECTS + 1


def test_fetch_follows_exactly_max_redirects():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    responses = iter([redirect("/1"), redirect("/2", 307), redirect("/3", 308), http_response(body=b"end")])

    def connect(ip, port, host, timeout):
        return FakeSock(next(responses))

    assert fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect) == (
        "https://smore.com/3",
        b"end",
    )


def test_fetch_redirect_without_location_fails():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    connect = connector_for({"93.184.216.34": http_response(302, b"", {"Content-Length": "0"})})
    with pytest.raises(FetchFailed):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)


def test_fetch_non_200_fails():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    connect = connector_for({"93.184.216.34": http_response(404, b"nope", reason="Not Found")})
    with pytest.raises(FetchFailed):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)


def test_fetch_body_over_limit_aborts():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    body = b"x" * (MAX_BYTES + 1)
    connect = connector_for({"93.184.216.34": http_response(body=body, headers={"Connection": "close"})})
    with pytest.raises(FetchFailed):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)


def test_fetch_connection_close_response_read_to_end():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    body = b"0123456789" * 10_000
    for headers in ({"Connection": "close"}, {"Connection": "close", "Content-Length": str(len(body))}):
        connect = connector_for({"93.184.216.34": http_response(body=body, headers=headers)}, max_chunk=1000)
        assert fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)[1] == body
        assert connect.socks[0].closed


def test_fetch_body_exactly_at_limit_ok():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    body = b"x" * MAX_BYTES
    connect = connector_for({"93.184.216.34": http_response(body=body)})
    assert fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)[1] == body


def test_fetch_declared_content_length_over_limit_aborts_before_reading():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    body = b"x" * (MAX_BYTES + 1)
    response = http_response(body=body, headers={"Content-Length": str(len(body))})
    connect = connector_for({"93.184.216.34": response})
    with pytest.raises(FetchFailed):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)
    assert connect.socks[0]._pos < 100_000


def test_fetch_lying_content_length_short_body_fails():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    response = http_response(body=b"short", headers={"Content-Length": "1000"})
    connect = connector_for({"93.184.216.34": response})
    with pytest.raises(FetchFailed):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)


def test_fetch_lying_content_length_long_body_truncated():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    response = http_response(body=b"abcdefgh" * 1000, headers={"Content-Length": "3"})
    connect = connector_for({"93.184.216.34": response})
    assert fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)[1] == b"abc"


def test_fetch_chunked_body():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    body = b"<html>" + b"chunky " * 50 + b"</html>"
    response = http_response(body=chunked(body), headers={"Transfer-Encoding": "chunked"})
    connect = connector_for({"93.184.216.34": response})
    assert fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)[1] == body


def test_fetch_chunked_body_over_limit_aborts():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    body = b"y" * (MAX_BYTES + 10)
    response = http_response(body=chunked(body, 1_000_000), headers={"Transfer-Encoding": "chunked"})
    connect = connector_for({"93.184.216.34": response})
    with pytest.raises(FetchFailed):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)


def test_fetch_gzip_body_decompressed():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    plain = b"<p>gzipped</p>" * 100
    payload = gzip.compress(plain)
    response = http_response(
        body=payload, headers={"Content-Encoding": "gzip", "Content-Length": str(len(payload))}
    )
    connect = connector_for({"93.184.216.34": response})
    assert fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)[1] == plain


def test_fetch_gzip_chunked_body_decompressed():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    plain = b"abc" * 5000
    response = http_response(
        body=chunked(gzip.compress(plain), 100),
        headers={"Content-Encoding": "gzip", "Transfer-Encoding": "chunked"},
    )
    connect = connector_for({"93.184.216.34": response})
    assert fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)[1] == plain


def test_fetch_gzip_bomb_aborts_at_limit():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    bomb = gzip.compress(b"\0" * (MAX_BYTES * 4))
    assert len(bomb) < MAX_BYTES // 10
    response = http_response(body=bomb, headers={"Content-Encoding": "gzip", "Content-Length": str(len(bomb))})
    connect = connector_for({"93.184.216.34": response})
    with pytest.raises(FetchFailed):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)


def test_fetch_gzip_decompression_output_is_bounded_per_call(monkeypatch):
    real = netguard.zlib.decompressobj
    largest = []

    class Spy:
        def __init__(self, wbits):
            self._d = real(wbits)

        def decompress(self, data, max_length=0):
            assert max_length > 0
            out = self._d.decompress(data, max_length)
            largest.append(len(out))
            return out

        def __getattr__(self, name):
            return getattr(self._d, name)

    monkeypatch.setattr(netguard.zlib, "decompressobj", Spy)
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    bomb = gzip.compress(b"\0" * (MAX_BYTES * 4))
    response = http_response(body=bomb, headers={"Content-Encoding": "gzip", "Content-Length": str(len(bomb))})
    connect = connector_for({"93.184.216.34": response})
    with pytest.raises(FetchFailed):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)
    assert max(largest) <= MAX_BYTES + 1


def test_fetch_truncated_gzip_fails():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    payload = gzip.compress(b"z" * 10000)[:-12]
    response = http_response(body=payload, headers={"Content-Encoding": "gzip", "Content-Length": str(len(payload))})
    connect = connector_for({"93.184.216.34": response})
    with pytest.raises(FetchFailed):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)


@pytest.mark.parametrize("encoding", ["deflate", "br", "zstd", "gzip, gzip"])
def test_fetch_unadvertised_content_encoding_fails(encoding):
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    response = http_response(body=b"abc", headers={"Content-Encoding": encoding, "Content-Length": "3"})
    connect = connector_for({"93.184.216.34": response})
    with pytest.raises(FetchFailed):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)


def test_fetch_sends_no_cookie_or_auth_headers_and_fixed_user_agent():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    responses = iter([
        http_response(302, b"", {"Location": "/next", "Set-Cookie": "sid=secret", "Content-Length": "0"}),
        http_response(body=b"ok"),
    ])
    socks = []

    def connect(ip, port, host, timeout):
        socks.append(FakeSock(next(responses)))
        return socks[-1]

    fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)

    for sock in socks:
        request = bytes(sock.sent).decode("latin-1")
        head = request.split("\r\n\r\n", 1)[0]
        names = [line.split(":", 1)[0].lower() for line in head.split("\r\n")[1:]]
        assert "cookie" not in names
        assert "authorization" not in names
        assert "proxy-authorization" not in names
        assert f"User-Agent: {USER_AGENT}" in head.split("\r\n")
        assert "Accept-Encoding: gzip" in head.split("\r\n")
        assert "secret" not in request
        assert names.count("host") == 1


def test_fetch_timeout_raises_fetchfailed():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    connect = connector_for({"93.184.216.34": b""}, error=socket.timeout("timed out"))
    with pytest.raises(FetchFailed):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)


def test_fetch_connect_failures_raise_fetchfailed():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    for error in (TimeoutError("t"), ConnectionRefusedError("r"), ssl.SSLCertVerificationError("bad cert")):
        def connect(ip, port, host, timeout, error=error):
            raise error

        with pytest.raises(FetchFailed):
            fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)


def test_fetch_garbage_response_raises_fetchfailed():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    connect = connector_for({"93.184.216.34": b"\x00\x01garbage\r\n\r\n"})
    with pytest.raises(FetchFailed):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)


def test_fetch_too_many_headers_raises_fetchfailed():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    headers = {f"X-H{i}": "v" for i in range(500)}
    headers["Content-Length"] = "2"
    connect = connector_for({"93.184.216.34": http_response(body=b"ok", headers=headers)})
    with pytest.raises(FetchFailed):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)


def test_fetch_oversized_header_block_raises_fetchfailed():
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    headers = {f"X-H{i}": "v" * 8000 for i in range(20)}
    headers["Content-Length"] = "2"
    connect = connector_for({"93.184.216.34": http_response(body=b"ok", headers=headers)})
    with pytest.raises(FetchFailed):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect)


def test_fetch_slow_drip_hits_overall_deadline():
    clock = FakeClock()
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    response = http_response(body=b"d" * 1000)
    connect = connector_for({"93.184.216.34": response}, max_chunk=1, clock=clock, step=0.5)

    with pytest.raises(FetchFailed):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect, clock=clock)

    sock = connect.socks[0]
    assert clock.now - 1000.0 <= TIMEOUT_SECONDS + 0.5
    assert all(0 < t <= TIMEOUT_SECONDS for t in sock.timeouts)
    assert sock.timeouts == sorted(sock.timeouts, reverse=True)
    assert sock.closed


def test_fetch_deadline_spans_redirect_hops():
    clock = FakeClock()
    resolver = resolver_for({"smore.com": ["93.184.216.34"]})
    seen = []

    def connect(ip, port, host, timeout):
        seen.append(timeout)
        clock.now += 6
        return FakeSock(redirect(f"/hop{len(seen)}"))

    with pytest.raises(FetchFailed):
        fetch("https://smore.com/", ALLOWED, resolver=resolver, connect=connect, clock=clock)
    assert len(seen) == 3
    assert seen[0] == TIMEOUT_SECONDS and seen[1] == TIMEOUT_SECONDS - 6


def test_default_connect_pins_ip_and_verifies_original_hostname(monkeypatch):
    opened = []
    wrapped = []

    class RawSock:
        def close(self):
            pass

    def fake_create_connection(address, timeout=None, *args, **kwargs):
        opened.append((address, timeout))
        return RawSock()

    def fake_wrap_socket(self, sock, server_hostname=None, **kwargs):
        wrapped.append((self, sock, server_hostname))
        return "tls-socket"

    monkeypatch.setattr(netguard.socket, "create_connection", fake_create_connection)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", fake_wrap_socket)

    result = netguard.connect_pinned("93.184.216.34", 443, "smore.com", 7.5)

    assert result == "tls-socket"
    assert opened == [(("93.184.216.34", 443), 7.5)]
    context, _, server_hostname = wrapped[0]
    assert server_hostname == "smore.com"
    assert context.check_hostname is True
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.minimum_version >= ssl.TLSVersion.TLSv1_2
