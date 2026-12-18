from __future__ import annotations

import http.client
import io
import ipaddress
import re
import socket
import ssl
import time
import zlib
from typing import Callable, NamedTuple
from urllib.parse import quote, urljoin, urlsplit

MAX_BYTES = 5_000_000
TIMEOUT_SECONDS = 15
MAX_REDIRECTS = 3
USER_AGENT = "school-compass-linkfetch/1.0"
MAX_HEADER_BYTES = 64 * 1024

_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_READ_CHUNK = 64 * 1024
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOSTNAME = re.compile(rf"(?=.{{1,253}}$){_LABEL}(?:\.{_LABEL})*")
_NUMERIC_LABEL = re.compile(r"[0-9]+|0x[0-9a-f]*")
_FORBIDDEN_URL_CHARS = re.compile(r"[\x00-\x20\x7f\\]")
_PATH_SAFE = "/%:@!$&'()*+,;=-._~"
_QUERY_SAFE = _PATH_SAFE + "?"

_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")
_DENIED_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "100.64.0.0/10",
        "169.254.0.0/16",
        "168.63.129.16/32",
        "192.0.0.0/24",
        "fd00:ec2::254/128",
        "fe80::/10",
        "fec0::/10",
        "fc00::/7",
    )
)


class Blocked(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class FetchFailed(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class FetchResult(NamedTuple):
    final_url: str
    body: bytes


def _normalise_host(host: str) -> str:
    host = host.lower()
    return host[:-1] if host.endswith(".") else host


def host_allowed(host: str, allowed: tuple[str, ...]) -> bool:
    host = _normalise_host(host)
    if not host or "" in host.split("."):
        return False
    for entry in allowed:
        entry = _normalise_host(entry)
        if not entry or "" in entry.split("."):
            continue
        if host == entry or host.endswith("." + entry):
            return True
    return False


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    return bool(_NUMERIC_LABEL.fullmatch(host.rsplit(".", 1)[-1]))


def check_url(url: str, allowed: tuple[str, ...]) -> tuple[str, str]:
    if _FORBIDDEN_URL_CHARS.search(url):
        raise Blocked("url contains whitespace, control or backslash characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise Blocked("malformed url") from None
    if parts.scheme != "https":
        raise Blocked("scheme is not https")
    if "@" in parts.netloc:
        raise Blocked("url contains userinfo")
    if port not in (None, 443):
        raise Blocked("port is not 443")
    raw_host = parts.hostname
    if not raw_host:
        raise Blocked("url has no host")
    host = _normalise_host(raw_host)
    if _is_ip_literal(host):
        raise Blocked("host is an ip address")
    if not _HOSTNAME.fullmatch(host):
        raise Blocked("host is not a plain ascii domain name")
    if not host_allowed(host, allowed):
        raise Blocked(f"host {host} is not allowlisted")
    path = quote(parts.path, safe=_PATH_SAFE) or "/"
    if parts.query:
        path += "?" + quote(parts.query, safe=_QUERY_SAFE)
    return host, path


def _flags_public(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or not addr.is_global
    ):
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.scope_id:
        return False
    return not any(addr.version == net.version and addr in net for net in _DENIED_NETWORKS)


def ip_is_public(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return _flags_public(addr.ipv4_mapped)
        if addr.teredo is not None:
            return False
        if addr.sixtofour is not None and not _flags_public(addr.sixtofour):
            return False
        bare = ipaddress.IPv6Address(int(addr))
        if bare in _NAT64:
            return _flags_public(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF))
        if bare in _IPV4_COMPATIBLE:
            return False
    return _flags_public(addr)


def resolve_public(host: str, resolver=socket.getaddrinfo) -> str:
    try:
        answers = resolver(host, 443, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise FetchFailed(f"dns lookup failed for {host}") from None
    ips = [
        sockaddr[0]
        for family, _type, _proto, _canon, sockaddr in answers
        if family in (socket.AF_INET, socket.AF_INET6)
    ]
    if not ips:
        raise FetchFailed(f"no addresses for {host}")
    for ip in ips:
        if not ip_is_public(ip):
            raise Blocked(f"{host} resolves to non-public address {ip}")
    return ips[0]


def connect_pinned(ip: str, port: int, host: str, timeout: float):
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    raw = socket.create_connection((ip, port), timeout=timeout)
    try:
        return context.wrap_socket(raw, server_hostname=host)
    except BaseException:
        raw.close()
        raise


class _DeadlineSocket:
    def __init__(self, sock, deadline: float, clock: Callable[[], float]):
        self._sock = sock
        self._deadline = deadline
        self._clock = clock

    def _arm(self) -> None:
        remaining = self._deadline - self._clock()
        if remaining <= 0:
            raise FetchFailed("timed out")
        self._sock.settimeout(remaining)

    def sendall(self, data) -> None:
        self._arm()
        self._sock.sendall(data)

    def recv_into(self, buffer, nbytes: int = 0) -> int:
        self._arm()
        return self._sock.recv_into(buffer, nbytes)

    def makefile(self, mode: str = "rb", *args, **kwargs):
        return io.BufferedReader(_DeadlineReader(self))

    def close(self) -> None:
        pass

    def release(self) -> None:
        self._sock.close()


class _DeadlineReader(io.RawIOBase):
    def __init__(self, sock: _DeadlineSocket):
        self._sock = sock

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        return self._sock.recv_into(buffer, len(buffer))


class _PinnedConnection(http.client.HTTPConnection):
    def __init__(self, host: str, sock: _DeadlineSocket):
        super().__init__(host, 443)
        self.sock = sock

    def connect(self) -> None:
        raise FetchFailed("connection already closed")


def _check_headers(response: http.client.HTTPResponse) -> None:
    size = sum(len(name) + len(value) + 4 for name, value in response.msg.items())
    if size > MAX_HEADER_BYTES:
        raise FetchFailed("response headers too large")


def _inflate(decomp, data: bytes, out: bytearray) -> None:
    while data and not decomp.eof:
        out += decomp.decompress(data, MAX_BYTES - len(out) + 1)
        if len(out) > MAX_BYTES:
            raise FetchFailed("decompressed body over size limit")
        data = decomp.unconsumed_tail


def _read_body(response: http.client.HTTPResponse) -> bytes:
    encoding = (response.getheader("Content-Encoding") or "identity").strip().lower()
    if encoding not in ("identity", "gzip", "x-gzip"):
        raise FetchFailed(f"unsupported content encoding {encoding!r}")
    declared = response.length
    if declared is not None and declared > MAX_BYTES:
        raise FetchFailed("declared body over size limit")
    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding != "identity" else None
    out = bytearray()
    received = 0
    while True:
        chunk = response.read(_READ_CHUNK)
        if not chunk:
            break
        received += len(chunk)
        if received > MAX_BYTES:
            raise FetchFailed("body over size limit")
        if decomp is None:
            out += chunk
        else:
            _inflate(decomp, chunk, out)
    if declared is not None and received != declared:
        raise FetchFailed("body shorter than declared length")
    if decomp is not None and not decomp.eof:
        raise FetchFailed("truncated gzip body")
    return bytes(out)


def _get(ip, host, path, deadline, connect, clock) -> tuple[int, str | None, bytes]:
    remaining = deadline - clock()
    if remaining <= 0:
        raise FetchFailed("timed out")
    sock = _DeadlineSocket(connect(ip, 443, host, remaining), deadline, clock)
    conn = _PinnedConnection(host, sock)
    try:
        conn.putrequest("GET", path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", host)
        conn.putheader("User-Agent", USER_AGENT)
        conn.putheader("Accept", "*/*")
        conn.putheader("Accept-Encoding", "gzip")
        conn.putheader("Connection", "close")
        conn.endheaders()
        response = conn.getresponse()
        _check_headers(response)
        if response.status in _REDIRECTS:
            return response.status, response.getheader("Location"), b""
        if response.status != 200:
            return response.status, None, b""
        return 200, None, _read_body(response)
    finally:
        conn.close()
        sock.release()


def fetch(
    url: str,
    allowed: tuple[str, ...],
    *,
    resolver=socket.getaddrinfo,
    connect=connect_pinned,
    clock: Callable[[], float] = time.monotonic,
) -> FetchResult:
    deadline = clock() + TIMEOUT_SECONDS
    current = url
    for _hop in range(MAX_REDIRECTS + 1):
        host, path = check_url(current, allowed)
        ip = resolve_public(host, resolver)
        final_url = f"https://{host}{path}"
        try:
            status, location, body = _get(ip, host, path, deadline, connect, clock)
        except (OSError, http.client.HTTPException, ValueError, zlib.error) as exc:
            raise FetchFailed(f"{type(exc).__name__}: {exc}") from None
        if status in _REDIRECTS:
            if not location:
                raise FetchFailed(f"redirect {status} without location")
            if _FORBIDDEN_URL_CHARS.search(location):
                raise Blocked("redirect location contains whitespace, control or backslash characters")
            current = urljoin(final_url, location)
            continue
        if status != 200:
            raise FetchFailed(f"http status {status}")
        return FetchResult(final_url, body)
    raise FetchFailed("too many redirects")
