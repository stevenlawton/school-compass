from __future__ import annotations

import re
import unicodedata
from html.parser import HTMLParser

TEXT_LIMIT = 20_000

_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
_DROPPED = {"script", "style", "noscript", "template", "iframe", "object", "head", "title"}
_BREAKS = {"p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4"}
_HIDDEN_STYLE = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\s*(?:!\s*important\s*)?(?:;|$)", re.I)
_CSS_COMMENT = re.compile(r"/\*.*?(?:\*/|$)", re.S)


def _is_hidden(tag: str, attrs) -> bool:
    if tag in _DROPPED:
        return True
    for name, value in attrs:
        name = name.lower()
        value = (value or "").strip()
        if name == "hidden":
            return True
        if name == "aria-hidden" and value.lower() == "true":
            return True
        if name == "style" and _HIDDEN_STYLE.search(_CSS_COMMENT.sub("", value)):
            return True
    return False


class _EnoughLinks(Exception):
    pass


class _TextExtractor(HTMLParser):
    def __init__(self, link_limit: int | None = None) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._stack: list[tuple[str, bool]] = []
        self._hidden = 0
        self.hrefs: dict[str, None] = {}
        self._link_limit = link_limit

    def handle_starttag(self, tag, attrs):
        hidden = _is_hidden(tag, attrs)
        if not self._hidden and not hidden and tag == "a":
            for name, value in attrs:
                if name.lower() == "href" and value:
                    href = value.strip()
                    if re.match(r"https?://", href, re.I):
                        self.hrefs.setdefault(href, None)
                        if self._link_limit is not None and len(self.hrefs) >= self._link_limit:
                            raise _EnoughLinks
        if tag in _VOID:
            if not self._hidden and tag in _BREAKS:
                self._chunks.append("\n")
            return
        self._stack.append((tag, hidden))
        if hidden:
            self._hidden += 1
        elif not self._hidden and tag in _BREAKS:
            self._chunks.append("\n")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        for i in range(len(self._stack) - 1, -1, -1):
            name, hidden = self._stack[i]
            if name == tag:
                for _, h in self._stack[i:]:
                    if h:
                        self._hidden -= 1
                del self._stack[i:]
                return
            if hidden:
                return

    def handle_data(self, data):
        if not self._hidden:
            self._chunks.append(data)

    def text(self) -> str:
        raw = "".join(self._chunks)
        return re.sub(r"\n\s*\n+", "\n\n", raw).strip()


def html_to_text(html: str, limit: int = TEXT_LIMIT) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    return parser.text()[:limit]


def extract_hrefs(html: str, limit: int | None = None) -> list[str]:
    parser = _TextExtractor(link_limit=limit)
    try:
        parser.feed(html)
        parser.close()
    except _EnoughLinks:
        pass
    return list(parser.hrefs)


_DASH = "-\u2010-\u2015\u2212\u2E3A\u2E3B\uFE58\uFE63\uFF0D"
_DASH_RUN = re.compile(rf"[{_DASH}](?:[ \t]*[{_DASH}]){{2,}}")
_DASH_CHAR = re.compile(rf"[{_DASH}]")


def _neutralise(text: str) -> str:
    return _DASH_RUN.sub(lambda m: _DASH_CHAR.sub("\u2013", m.group()), text)


def clean_untrusted(text: str, multiline: bool) -> str:
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    out = []
    for c in text:
        category = unicodedata.category(c)
        if category == "Cf":
            continue
        if category in ("Zl", "Zp") or (category == "Cc" and c in "\n\x0b\x0c\x1c\x1d\x1e\x85"):
            out.append("\n" if multiline else " ")
        elif category == "Cc":
            out.append(c if c == "\t" else ("" if multiline else " "))
        else:
            out.append(c)
    text = "".join(out)
    if not multiline:
        text = re.sub(r"\s+", " ", text).strip()
    return _neutralise(text)


def header_text(text: str) -> str:
    return clean_untrusted(text, multiline=False)
