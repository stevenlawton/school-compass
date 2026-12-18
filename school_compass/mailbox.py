from __future__ import annotations

import email
import email.policy
import imaplib
import logging
import re
import shutil
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any, Callable

from school_compass.office import OfficeError, office_to_text
from school_compass.textsafe import clean_untrusted, extract_hrefs, html_to_text

log = logging.getLogger(__name__)

ALLOWED_ATTACHMENT_TYPES = {"application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp"}
ALLOWED_ATTACHMENT_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp"}
OFFICE_EXTENSIONS = {".docx", ".xlsx", ".pptx"}
DENIED_EXTENSIONS = {".docm", ".xlsm", ".pptm", ".doc", ".xls", ".ppt"}
MAX_LINKS = 100
MAX_FILENAME_BYTES = 200
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_URL_TRAILING = ".,;:!?)]>'\""
GOOGLE_AUTHSERV_ID = "mx.google.com"
_SAFE_CHARS = re.compile(r"[^A-Za-z0-9._ -]+")


@dataclass(frozen=True)
class Attachment:
    filename: str
    path: Path
    forward: bool = True


@dataclass(frozen=True)
class Email:
    message_id: str
    subject: str
    sender: str
    date: datetime
    body: str
    attachments: tuple[Attachment, ...]
    attachment_dir: Path
    label: str = ""
    html_links: tuple[str, ...] = ()
    auth_results: str = ""
    linked_files: tuple[Attachment, ...] = ()


def safe_filename(name: str) -> str:
    name = Path(name).name
    name = _SAFE_CHARS.sub("_", name).strip(" .")
    return name or "attachment"


def _part_text(part: EmailMessage | None, lenient: bool = False) -> str:
    if part is None:
        return ""
    try:
        return part.get_content()
    except (LookupError, ValueError, UnicodeError, KeyError):
        if not lenient:
            return ""
        payload = part.get_payload(decode=True)
        if isinstance(payload, (bytes, bytearray)):
            return bytes(payload).decode("utf-8", errors="replace")
        return ""


def _body_text(msg: EmailMessage) -> str:
    plain = msg.get_body(preferencelist=("plain",))
    if plain is not None:
        return _part_text(plain, lenient=True).strip()
    html_part = msg.get_body(preferencelist=("html",))
    if html_part is not None:
        return html_to_text(_part_text(html_part, lenient=True))
    return ""


def _fit_filename(filename: str, reserve: int) -> str:
    budget = MAX_FILENAME_BYTES - reserve
    if len(filename.encode()) <= budget:
        return filename
    suffix = Path(filename).suffix
    if len(suffix.encode()) > 20:
        suffix = ""
    stem = filename[: len(filename) - len(suffix)] if suffix else filename
    stem_budget = budget - len(suffix.encode())
    stem = stem.encode()[: max(stem_budget, 1)].decode(errors="ignore").rstrip(" .") or "attachment"
    return stem + suffix


def _unique_path(directory: Path, filename: str) -> Path:
    path = directory / filename
    counter = 1
    while path.exists():
        stem, dot, suffix = filename.rpartition(".")
        path = directory / (f"{stem}-{counter}.{suffix}" if dot and stem else f"{filename}-{counter}")
        counter += 1
    return path


def _save_attachments(msg: EmailMessage, attachment_dir: Path) -> tuple[Attachment, ...]:
    saved: list[Attachment] = []
    for part in msg.iter_attachments():
        try:
            saved.extend(_save_one(part, attachment_dir))
        except OSError as exc:
            log.warning("could not save attachment %r: %s", part.get_filename(), exc)
    return tuple(saved)


def _save_one(part: EmailMessage, attachment_dir: Path) -> list[Attachment]:
    ctype = part.get_content_type()
    raw_name = part.get_filename() or ""
    extension = Path(safe_filename(raw_name)).suffix.lower() if raw_name else ""
    if extension in DENIED_EXTENSIONS:
        log.info("skipping denied attachment %r", raw_name)
        return []
    is_office = extension in OFFICE_EXTENSIONS
    if not is_office and ctype not in ALLOWED_ATTACHMENT_TYPES and extension not in ALLOWED_ATTACHMENT_EXTENSIONS:
        log.info("skipping attachment %r of type %s", raw_name, ctype)
        return []
    filename = _fit_filename(safe_filename(raw_name or f"attachment.{ctype.split('/')[1]}"), 4 + 12)
    data = part.get_payload(decode=True) or b""
    text = None
    if is_office:
        try:
            text = clean_untrusted(office_to_text(data, extension), multiline=True)
        except Exception as exc:
            log.warning("skipping unreadable Office attachment %r: %s", filename, exc)
            return []
    attachment_dir.mkdir(parents=True, exist_ok=True)
    path = _unique_path(attachment_dir, filename)
    path.write_bytes(data)
    result = [Attachment(filename=path.name, path=path)]
    if text is not None:
        sidecar = _unique_path(attachment_dir, f"{path.name}.txt")
        sidecar.write_text(text, encoding="utf-8")
        result.append(Attachment(filename=sidecar.name, path=sidecar, forward=False))
    return result


def _has_host(url: str) -> bool:
    try:
        return bool(urlsplit(url).hostname)
    except ValueError:
        return False


def _plain_urls(text: str) -> list[str]:
    urls: list[str] = []
    for m in _URL_RE.finditer(text):
        url = m.group(0).rstrip(_URL_TRAILING)
        if _has_host(url):
            urls.append(url)
            if len(urls) >= MAX_LINKS:
                break
    return urls


def _collect_links(msg: EmailMessage) -> tuple[str, ...]:
    links: dict[str, None] = {}
    html_part = msg.get_body(preferencelist=("html",))
    if html_part is not None:
        for url in extract_hrefs(_part_text(html_part), limit=MAX_LINKS * 4):
            if _has_host(url):
                links.setdefault(url, None)
            if len(links) >= MAX_LINKS:
                return tuple(links)
    plain = msg.get_body(preferencelist=("plain",))
    if plain is not None:
        for url in _plain_urls(_part_text(plain)):
            links.setdefault(url, None)
            if len(links) >= MAX_LINKS:
                break
    return tuple(links)


def _auth_results(msg: EmailMessage) -> str:
    headers = msg.get_all("Authentication-Results") or []
    if not headers:
        return ""
    value = str(headers[0])
    if value.split(";", 1)[0].strip().lower() != GOOGLE_AUTHSERV_ID:
        return ""
    return value.strip()


def _parse_date(value: str | None) -> datetime:
    if value:
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
        except (TypeError, ValueError):
            pass
    return datetime.now(timezone.utc)


def parse_email(raw: bytes, fallback_id: str, attachment_dir: Path, label: str = "") -> Email:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    message_id = (msg.get("Message-ID") or "").strip() or fallback_id
    return Email(
        message_id=message_id,
        subject=(msg.get("Subject") or "(no subject)").strip(),
        sender=(msg.get("From") or "(unknown sender)").strip(),
        date=_parse_date(msg.get("Date")),
        body=_body_text(msg),
        attachments=_save_attachments(msg, attachment_dir),
        attachment_dir=attachment_dir,
        label=label,
        html_links=_collect_links(msg),
        auth_results=_auth_results(msg),
    )


def _header_message_id(raw: bytes) -> str:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    return (msg.get("Message-ID") or "").strip()


class Mailbox:
    def __init__(self, host: str, user: str, password: str, labels: tuple[str, ...],
                 client_factory: Callable[[str, int], Any] = imaplib.IMAP4_SSL) -> None:
        self._host = host
        self._user = user
        self._password = password
        self._labels = labels
        self._client_factory = client_factory

    def fetch_new(self, since: date, is_processed: Callable[[str], bool],
                  attachment_root: Path) -> list[Email]:
        client = self._client_factory(self._host, 993)
        emails: list[Email] = []
        seen: set[str] = set()
        try:
            client.login(self._user, self._password)
            for label in self._labels:
                client.select(f'"{label}"', readonly=True)
                _, data = client.uid("SEARCH", None, "SINCE", since.strftime("%d-%b-%Y"))
                uids = [u.decode() for u in (data[0] or b"").split()]
                for uid in uids:
                    fallback_id = f"{label}:{uid}"
                    _, header = client.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
                    message_id = _header_message_id(_payload(header)) or fallback_id
                    if message_id in seen or is_processed(message_id):
                        continue
                    seen.add(message_id)
                    _, full = client.uid("FETCH", uid, "(BODY.PEEK[])")
                    attachment_dir = attachment_root / safe_filename(message_id)
                    try:
                        emails.append(parse_email(_payload(full), fallback_id, attachment_dir, label))
                    except Exception as exc:
                        log.error("skipping unparseable message %s: %s", message_id, type(exc).__name__)
                        shutil.rmtree(attachment_dir, ignore_errors=True)
            return emails
        finally:
            try:
                client.logout()
            except Exception:
                log.debug("logout failed", exc_info=True)


def _payload(fetch_response: list) -> bytes:
    for item in fetch_response:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return b""
