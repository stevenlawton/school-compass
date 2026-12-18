from __future__ import annotations

import html
import json
import re
import urllib.request
import uuid
from pathlib import Path
from typing import Callable

MAX_LEN = 4096
CAPTION_MAX_LEN = 1024
MAX_DETAILS = 600
MAX_LOCATION = 120
MAX_ACTION = 200
MAX_REPLACES = 300
MAX_HEADER = 200
MAX_SOURCE_LINE = 2 * MAX_HEADER + 3
MAX_BULLETS = 5
_TAG = re.compile(r"<(/?)([A-Za-z]+)[^<>]*>")
PostFn = Callable[[str, dict], dict]
GetFn = Callable[[str, dict], dict]
UploadFn = Callable[[str, dict[str, str], str, bytes], dict]


class TelegramError(Exception):
    pass


def escape(text: str) -> str:
    return html.escape(text, quote=False)


def cap(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _safe_prefix(text: str, end: int) -> str:
    cut = text[:end]
    lt = cut.rfind("<")
    if lt > cut.rfind(">"):
        cut = cut[:lt]
    amp = cut.rfind("&")
    if amp != -1 and ";" not in cut[amp:]:
        cut = cut[:amp]
    return cut


def _closers(text: str) -> str:
    stack: list[str] = []
    for m in _TAG.finditer(text):
        name = m.group(2).lower()
        if not m.group(1):
            stack.append(name)
        elif name in stack:
            del stack[len(stack) - 1 - stack[::-1].index(name):]
    return "".join(f"</{name}>" for name in reversed(stack))


def truncate(text: str, limit: int = MAX_LEN) -> str:
    if len(text) <= limit:
        return text
    end = limit - 1
    while end > 0:
        cut = _safe_prefix(text, end)
        closers = _closers(cut)
        if len(cut) + 1 + len(closers) <= limit:
            return cut + "…" + closers
        end = len(cut) - 1
    return "…"


def _urllib_post(url: str, payload: dict) -> dict:
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def encode_multipart(fields: dict[str, str], file_field: str, filename: str,
                     data: bytes) -> tuple[bytes, str]:
    boundary = f"----school-compass-{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode()
        )
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; "
        f"filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n".encode()
        + data + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _urllib_get(url: str, params: dict) -> dict:
    data = json.dumps(params).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    timeout = int(params.get("timeout", 0)) + 15
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def _urllib_upload(url: str, fields: dict[str, str], filename: str, data: bytes) -> dict:
    body, content_type = encode_multipart(fields, "document", filename, data)
    req = urllib.request.Request(url, data=body, headers={"Content-Type": content_type})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode())


def _who_line(kids: tuple[str, ...], source: str | None) -> str:
    parts = []
    if kids:
        parts.append(escape(", ".join(kids)))
    if source:
        parts.append(escape(source))
    return "👥 " + " · ".join(parts)


class Telegram:
    def __init__(self, token: str, chat_id: str, post: PostFn | None = None,
                 upload: UploadFn | None = None, get: GetFn | None = None) -> None:
        self._base = f"https://api.telegram.org/bot{token}"
        self._url = f"{self._base}/sendMessage"
        self._document_url = f"{self._base}/sendDocument"
        self.chat_id = chat_id
        self._chat_id = chat_id
        self._post = post or _urllib_post
        self._upload = upload or _urllib_upload
        self._get = get or _urllib_get

    def send_note(self, text: str) -> int | None:
        return self._send(escape(text))

    def send_html(self, html_text: str) -> int | None:
        return self._send(html_text)

    def send_fact(self, about: str, fact: str, fact_id: int, replaces: str | None = None) -> int | None:
        markup = {"inline_keyboard": [[
            {"text": "👍 Keep", "callback_data": f"fact:ok:{fact_id}"},
            {"text": "👎 Wrong", "callback_data": f"fact:no:{fact_id}"},
        ]]}
        text = f"🧠 Learned about <b>{escape(about)}</b>: {escape(fact)}"
        if replaces:
            text += f"\nReplaces: {escape(cap(replaces, MAX_REPLACES))}"
        return self._send(text, reply_markup=markup)

    def get_updates(self, offset: int | None, timeout: int = 30) -> list[dict]:
        params: dict = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            params["offset"] = offset
        response = self._get(f"{self._base}/getUpdates", params)
        if not response.get("ok"):
            raise TelegramError(response.get("description", "getUpdates failed"))
        return list(response.get("result") or [])

    def set_commands(self, commands: list[tuple[str, str]]) -> None:
        self._post(f"{self._base}/setMyCommands",
                   {"commands": [{"command": c, "description": d} for c, d in commands]})

    def answer_callback(self, callback_id: str, text: str) -> None:
        self._post(f"{self._base}/answerCallbackQuery", {"callback_query_id": callback_id, "text": text})

    def clear_buttons(self, message_id: int) -> None:
        self._post(f"{self._base}/editMessageReplyMarkup",
                   {"chat_id": self._chat_id, "message_id": message_id,
                    "reply_markup": {"inline_keyboard": []}})

    def send_summary(self, headline: str, bullets: list[str], sender: str, subject: str,
                     kids: tuple[str, ...] = (), source: str | None = None) -> None:
        lines = [f"<b>{escape(headline)}</b>"]
        if kids or source:
            lines.append(_who_line(kids, source))
        lines.append("")
        lines += [f"• {escape(b)}" for b in bullets[:MAX_BULLETS]]
        lines += ["", f"<i>{escape(cap(subject, MAX_HEADER))} — {escape(cap(sender, MAX_HEADER))}</i>"]
        self._send("\n".join(lines))

    def send_event(self, title: str, when_text: str, location: str | None, details: str,
                   action_required: str | None, url: str, source: str,
                   kids: tuple[str, ...] = (), organisation: str | None = None) -> None:
        lines = [f"📅 <b>{escape(title)}</b>", escape(when_text)]
        if location:
            lines.append(f"📍 {escape(cap(location, MAX_LOCATION))}")
        if kids or organisation:
            lines.append(_who_line(kids, organisation))
        lines += ["", escape(cap(details, MAX_DETAILS))]
        if action_required:
            lines += ["", f"⚠️ {escape(cap(action_required, MAX_ACTION))}"]
        lines += ["", f"<i>{escape(cap(source, MAX_SOURCE_LINE))}</i>"]
        markup = {"inline_keyboard": [[{"text": "Add to calendar", "url": url}]]}
        self._send("\n".join(lines), reply_markup=markup)

    def send_document(self, path: Path, caption: str) -> None:
        fields = {
            "chat_id": self._chat_id,
            "caption": truncate(escape(cap(caption, MAX_HEADER)), CAPTION_MAX_LEN),
            "parse_mode": "HTML",
        }
        response = self._upload(self._document_url, fields, path.name, path.read_bytes())
        if not response.get("ok"):
            raise TelegramError(response.get("description", "unknown Telegram error"))

    def _send(self, html_text: str, reply_markup: dict | None = None) -> int | None:
        payload = {
            "chat_id": self._chat_id,
            "text": truncate(html_text),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        response = self._post(self._url, payload)
        if not response.get("ok"):
            raise TelegramError(response.get("description", "unknown Telegram error"))
        result = response.get("result") or {}
        return result.get("message_id") if isinstance(result, dict) else None
