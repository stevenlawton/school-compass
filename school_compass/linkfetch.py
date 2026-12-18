import logging
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from school_compass import netguard
from school_compass.mailbox import Attachment
from school_compass.render import BudgetSpent, RenderFailed
from school_compass.textsafe import clean_untrusted, header_text, html_to_text

log = logging.getLogger(__name__)

MAX_LINKS = 5
RENDER_TEXT_LIMIT = 30_000
LINKS_DISABLED = "links disabled"
OVER_LIMIT = "over limit"
NOT_ALLOWLISTED = "not allowlisted"
ROUTINE_SKIPS = frozenset({LINKS_DISABLED, OVER_LIMIT, NOT_ALLOWLISTED})
_HTML_MARKERS = (b"<html", b"<!doctype html", b"<body", b"<p", b"<div", b"<h1")


@dataclass(frozen=True)
class LinkResult:
    files: tuple[Attachment, ...]
    skipped: tuple[tuple[str, str], ...]


def _sniff(body: bytes) -> str | None:
    if body.startswith(b"%PDF-"):
        return "pdf"
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if body.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if body.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "webp"
    head = body[:2048].lstrip(b"\xef\xbb\xbf \t\r\n\x0c").lower()
    if any(marker in head for marker in _HTML_MARKERS):
        try:
            body.decode("utf-8")
        except UnicodeDecodeError:
            return None
        return "html"
    return None


def host_of(url: str) -> str:
    try:
        return urlsplit(url).hostname or "?"
    except ValueError:
        return "?"


def _fetched(url: str, allowed: tuple[str, ...], fetch) -> tuple[str, bytes | None, str | None]:
    try:
        result = fetch(url, allowed)
    except netguard.Blocked as exc:
        return "", None, f"blocked: {exc.reason}"
    except netguard.FetchFailed as exc:
        return "", None, f"failed: {exc.reason}"
    except Exception as exc:
        log.warning("link fetch error for host %s: %s", host_of(url), type(exc).__name__)
        return "", None, f"error: {type(exc).__name__}"
    try:
        kind = _sniff(result.body)
        if kind is None:
            return "", None, "unsupported content"
        if kind != "html":
            return kind, result.body, None
        text = clean_untrusted(html_to_text(result.body.decode("utf-8", errors="replace")),
                               multiline=True)
    except Exception as exc:
        log.warning("link save error for host %s: %s", host_of(url), type(exc).__name__)
        return "", None, f"error: {type(exc).__name__}"
    if not text.strip():
        return "", None, "empty page"
    return "txt", f"Source: {header_text(result.final_url)}\n\n{text}".encode(), None


def _rendered(url: str, render, render_domains: tuple[str, ...]) -> tuple[bytes | None, str | None]:
    try:
        netguard.check_url(url, render_domains)
    except netguard.Blocked as exc:
        return None, f"blocked: {exc.reason}"
    try:
        raw = render(url)
    except BudgetSpent as exc:
        return None, exc.reason
    except RenderFailed as exc:
        return None, f"render failed: {exc.reason}"
    except Exception as exc:
        log.warning("render error for host %s: %s", host_of(url), type(exc).__name__)
        return None, f"render failed: {type(exc).__name__}"
    text = clean_untrusted(raw, multiline=True).strip()[:RENDER_TEXT_LIMIT]
    if not text.strip():
        return None, "render failed: empty text"
    return f"Source: {header_text(url)}\n\n{text}".encode(), None


def fetch_links(
    urls: tuple[str, ...],
    allowed: tuple[str, ...],
    dest: Path,
    *,
    fetch=netguard.fetch,
    render=None,
    render_domains: tuple[str, ...] = (),
) -> LinkResult:
    unique = tuple(dict.fromkeys(urls))
    if not allowed:
        return LinkResult((), tuple((u, LINKS_DISABLED) for u in unique))

    files: list[Attachment] = []
    reasons: dict[str, str] = {}
    candidates: list[str] = []
    for url in unique:
        if not netguard.host_allowed(host_of(url), allowed):
            reasons[url] = NOT_ALLOWLISTED
        elif len(candidates) >= MAX_LINKS:
            reasons[url] = OVER_LIMIT
        else:
            candidates.append(url)
    for url in candidates:
        if render is not None and netguard.host_allowed(host_of(url), render_domains):
            kind = "txt"
            data, reason = _rendered(url, render, render_domains)
        else:
            kind, data, reason = _fetched(url, allowed, fetch)
        if reason:
            reasons[url] = reason
            continue
        path = dest / f"link-{len(files) + 1}.{kind}"
        try:
            dest.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        except Exception as exc:
            log.warning("link save error for host %s: %s", host_of(url), type(exc).__name__)
            reasons[url] = f"error: {type(exc).__name__}"
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        files.append(Attachment(filename=path.name, path=path, forward=False))

    skipped = tuple((u, reasons[u]) for u in unique if u in reasons)
    return LinkResult(tuple(files), skipped)
