from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile

from .textsafe import TEXT_LIMIT

MAX_UNCOMPRESSED = 20 * 1024 * 1024
MAX_ENTRIES = 1000
MAX_XML_PART = 5 * 1024 * 1024
_FORBIDDEN = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)", re.I)
_NUM = re.compile(r"(\d+)")


class OfficeError(Exception):
    pass


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _natural(name: str):
    return [int(p) if p.isdigit() else p for p in _NUM.split(name)]


class _Archive:
    def __init__(self, data: bytes):
        try:
            self.zf = zipfile.ZipFile(io.BytesIO(data))
            infos = self.zf.infolist()
        except (zipfile.BadZipFile, ValueError, NotImplementedError, OSError) as exc:
            raise OfficeError("not a valid Office file") from exc
        if len(infos) > MAX_ENTRIES:
            raise OfficeError("too many entries in archive")
        if sum(i.file_size for i in infos) > MAX_UNCOMPRESSED:
            raise OfficeError("archive too large when uncompressed")
        self.names = [i.filename for i in infos]
        self.remaining = MAX_UNCOMPRESSED

    def read_xml(self, name: str) -> ET.Element:
        try:
            with self.zf.open(name) as fh:
                limit = min(self.remaining, MAX_XML_PART)
                raw = fh.read(limit + 1)
        except (zipfile.BadZipFile, KeyError, RuntimeError, NotImplementedError, OSError, EOFError) as exc:
            raise OfficeError("unreadable archive entry") from exc
        if len(raw) > limit:
            raise OfficeError("archive part too large when uncompressed")
        self.remaining -= len(raw)
        if b"\x00" in raw or _FORBIDDEN.search(raw):
            raise OfficeError("XML with DOCTYPE or entity declarations refused")
        try:
            return ET.fromstring(raw)
        except ET.ParseError as exc:
            raise OfficeError("malformed XML") from exc

    def matching(self, pattern: str) -> list[str]:
        rx = re.compile(pattern)
        return sorted((n for n in self.names if rx.fullmatch(n)), key=_natural)


class _Budget:
    def __init__(self, limit: int = TEXT_LIMIT):
        self.remaining = limit
        self.parts: list[str] = []
        self.started = False

    @property
    def full(self) -> bool:
        return self.remaining <= 0

    def add(self, text: str) -> None:
        if self.remaining <= 0 or not text:
            return
        text = text[: self.remaining]
        self.remaining -= len(text)
        self.parts.append(text)

    def new_line(self, sep: str = "\n") -> None:
        if self.started:
            self.add(sep)
        self.started = True

    def text(self) -> str:
        return "".join(self.parts)


def _paragraphs(root: ET.Element, para: str, text: str, out: _Budget) -> None:
    for el in root.iter():
        if out.full:
            return
        name = _local(el.tag)
        if name == para:
            out.new_line()
        elif name == text:
            out.add(el.text or "")


def _docx(arc: _Archive, out: _Budget) -> None:
    if "word/document.xml" not in arc.names:
        raise OfficeError("missing word/document.xml")
    _paragraphs(arc.read_xml("word/document.xml"), "p", "t", out)


def _si_text(si: ET.Element) -> str:
    parts = []
    for child in si:
        name = _local(child.tag)
        if name == "t":
            parts.append(child.text or "")
        elif name == "r":
            parts.extend(t.text or "" for t in child if _local(t.tag) == "t")
    return "".join(parts)[:TEXT_LIMIT]


def _xlsx(arc: _Archive, out: _Budget) -> None:
    shared: list[str] = []
    if "xl/sharedStrings.xml" in arc.names:
        for si in arc.read_xml("xl/sharedStrings.xml"):
            if _local(si.tag) == "si":
                shared.append(_si_text(si))
    sheets = arc.matching(r"xl/worksheets/sheet\d+\.xml")
    if not sheets:
        raise OfficeError("no worksheets")
    for name in sheets:
        for row in arc.read_xml(name).iter():
            if out.full:
                return
            if _local(row.tag) != "row":
                continue
            out.new_line()
            first = True
            for c in row:
                if _local(c.tag) != "c":
                    continue
                if out.full:
                    return
                if not first:
                    out.add("\t")
                first = False
                kind = c.get("t")
                if kind == "inlineStr":
                    out.add(_si_text(next((e for e in c if _local(e.tag) == "is"), c)))
                    continue
                v = next((e.text or "" for e in c if _local(e.tag) == "v"), "")
                if kind == "s":
                    try:
                        v = shared[int(v)]
                    except (ValueError, IndexError):
                        v = ""
                out.add(v)


def _pptx(arc: _Archive, out: _Budget) -> None:
    slides = arc.matching(r"ppt/slides/slide\d+\.xml")
    if not slides:
        raise OfficeError("no slides")
    for name in slides:
        if out.full:
            return
        _paragraphs(arc.read_xml(name), "p", "t", out)


_HANDLERS = {".docx": _docx, ".xlsx": _xlsx, ".pptx": _pptx}


def office_to_text(data: bytes, extension: str) -> str:
    handler = _HANDLERS.get((extension or "").lower())
    if handler is None:
        raise OfficeError(f"unsupported file type: {extension!r}")
    out = _Budget()
    handler(_Archive(data), out)
    return out.text()
