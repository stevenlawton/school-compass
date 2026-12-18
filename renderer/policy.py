from __future__ import annotations

import ipaddress
import json
import re
from urllib.parse import parse_qs, urlsplit

TEXT_LIMIT = 30_000
MAX_URL_LENGTH = 2048
MAX_REQUEST_TARGET = 4096
MAX_BLOCKED_HOSTS = 50
MAX_WORKER_OUTPUT = 1_000_000

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOSTNAME = re.compile(rf"(?=.{{1,253}}$){_LABEL}(?:\.{_LABEL})+")
_NUMERIC_LABEL = re.compile(r"[0-9]+|0x[0-9a-f]*")
_FORBIDDEN_URL_CHARS = re.compile(r"[\x00-\x20\x7f\\]")
_TRANSIENT = re.compile(r"(?:render timed out|page content did not load in time|TimeoutError\b.*"
                        r"|\w+: net::ERR_(?:TIMED_OUT|CONNECTION_[A-Z_]+))")


class Refused(Exception):
    def __init__(self, reason: str, blocked: dict[str, int] | None = None):
        super().__init__(reason)
        self.reason = reason
        self.blocked = blocked or {}


def _normalise(host: str) -> str:
    host = host.lower()
    return host[:-1] if host.endswith(".") else host


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    return bool(_NUMERIC_LABEL.fullmatch(host.rsplit(".", 1)[-1]))


def parse_hosts(raw: str) -> tuple[str, ...]:
    hosts: list[str] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        host = _normalise(item)
        if not host.isascii() or _is_ip_literal(host) or not _HOSTNAME.fullmatch(host):
            raise ValueError(f"RENDER_HOSTS entry {item!r} must be a bare domain such as example.com")
        hosts.append(host)
    return tuple(dict.fromkeys(hosts))


def host_allowed(host: str, allowed: tuple[str, ...]) -> bool:
    host = _normalise(host or "")
    if not host or "" in host.split("."):
        return False
    return any(host == entry or host.endswith("." + entry) for entry in allowed)


def host_of(url) -> str:
    try:
        return _normalise(urlsplit(url).hostname or "") or "?"
    except (ValueError, TypeError, AttributeError):
        return "?"


def check_url(url: str, allowed: tuple[str, ...]) -> str:
    if not isinstance(url, str):
        raise Refused("url is not a string")
    if len(url) > MAX_URL_LENGTH:
        raise Refused("url too long")
    if _FORBIDDEN_URL_CHARS.search(url):
        raise Refused("url contains forbidden characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise Refused("malformed url") from None
    if parts.scheme != "https":
        raise Refused("scheme is not https")
    if "@" in parts.netloc:
        raise Refused("url contains userinfo")
    if port not in (None, 443):
        raise Refused("port is not 443")
    if not parts.hostname:
        raise Refused("url has no host")
    host = _normalise(parts.hostname)
    if not host.isascii():
        raise Refused("hostname is not ascii")
    if _is_ip_literal(host):
        raise Refused("host is an ip address")
    if not _HOSTNAME.fullmatch(host):
        raise Refused("hostname is not a plain domain name")
    if not host_allowed(host, allowed):
        raise Refused("host is not allowed")
    return host


def request_decision(url, allowed: tuple[str, ...]) -> str | None:
    try:
        check_url(url, allowed)
    except Refused as exc:
        return exc.reason
    except Exception as exc:
        return f"unparseable: {type(exc).__name__}"
    return None


def final_url_refusal(validated_url, final_url, allowed: tuple[str, ...]) -> str | None:
    reason = request_decision(final_url, allowed)
    if reason:
        return reason
    if host_of(final_url) != host_of(validated_url):
        return "host changed"
    return None


def is_transient(reason: str) -> bool:
    return bool(_TRANSIENT.fullmatch(reason))


def resolver_rules(allowed: tuple[str, ...]) -> str:
    rules = ["MAP * ~NOTFOUND"]
    for host in allowed:
        rules += [f"EXCLUDE {host}", f"EXCLUDE *.{host}"]
    return ", ".join(rules)


def parse_request_path(target: str) -> str:
    if len(target) > MAX_REQUEST_TARGET:
        raise Refused("request too long")
    path, _, query = target.partition("?")
    if path != "/render":
        raise Refused("not found")
    try:
        params = parse_qs(query, keep_blank_values=True, max_num_fields=4)
    except ValueError:
        raise Refused("bad query") from None
    values = params.get("url", [])
    if not values or not values[0]:
        raise Refused("missing url")
    if len(values) != 1 or len(params) != 1:
        raise Refused("exactly one url parameter expected")
    return values[0]


def cap_text(text: str) -> str:
    return text.strip()[:TEXT_LIMIT]


class BlockedLog:
    def __init__(self) -> None:
        self._counts: dict[str, int] = {}
        self._other = 0

    def add(self, url, reason: str) -> None:
        host = host_of(url)
        if host in self._counts or len(self._counts) < MAX_BLOCKED_HOSTS:
            self._counts[host] = self._counts.get(host, 0) + 1
        else:
            self._other += 1

    def counts(self) -> dict[str, int]:
        counts = dict(self._counts)
        if self._other:
            counts["(other)"] = self._other
        return counts


def parse_worker_output(raw: bytes) -> tuple[str, dict[str, int]]:
    if len(raw) > MAX_WORKER_OUTPUT:
        raise Refused("worker output too large")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("worker produced no result") from None
    if not isinstance(data, dict):
        raise Refused("worker produced no result")
    blocked = data.get("blocked")
    blocked = {str(k): int(v) for k, v in blocked.items() if isinstance(v, int)} if isinstance(blocked, dict) else {}
    if isinstance(data.get("error"), str):
        raise Refused(data["error"][:200], blocked)
    text = data.get("text")
    if not isinstance(text, str):
        raise Refused("worker produced no text", blocked)
    return cap_text(text), blocked
