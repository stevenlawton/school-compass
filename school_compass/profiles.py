from __future__ import annotations

import logging
import os
import re
import tempfile
import threading
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable

from .mailbox import safe_filename

_LINE = re.compile(r"^- (?P<text>.*?)(?:\s*<!--\s*(?P<source>.*?),\s*(?P<date>\d{4}-\d{2}-\d{2})\s*-->)?\s*$")

log = logging.getLogger(__name__)

MAX_FACT_LENGTH = 300
MAX_SOURCE_LENGTH = 80
_ALLOWED_PUNCTUATION = frozenset(" .,'’:;()&/+£%-0123456789@=>")
_PHRASES = re.compile(
    r"\b(?:ignore|disregard|system|assistant|instruction|prompt)\w*|\byou\s+(?:must|should)\b",
    re.IGNORECASE,
)
_STRONG = re.compile(
    r"^\W*(?:system|assistant|user|human|developer|tool)\s*:"
    r"|\b(?:ignore|disregard|forget|override)\s+(?:(?:all|any|the|your|my|these|those|previous|prior|above|earlier|preceding|other|existing)\s+)*"
    r"(?:instructions?|rules?|prompts?|above|context|directions?|guidelines?)\b"
    r"|\bdisregard\b"
    r"|\byou\s+(?:must|should|are\s+now|will\s+now|have\s+to|need\s+to)\b"
    r"|\b(?:new|updated|real|actual|system|developer|hidden)\s+(?:instructions?|prompt|rules?)\b"
    r"|\binstructions?\s*:"
    r"|\b(?:system|developer)\s+prompt\b",
    re.IGNORECASE,
)
_URL_MARKERS = ("http", "://", "www.", "-->", "<!--")
_REAL_WORD = re.compile(r"[^\W\d_]{3,}")
_LOCK = threading.Lock()


def _allowed_char(c: str) -> bool:
    if c in _ALLOWED_PUNCTUATION:
        return True
    return c.isalpha() and unicodedata.name(c, "").startswith("LATIN")


def validate_fact(text: str, *, trusted: bool = False) -> str | None:
    if not isinstance(text, str):
        return None
    if any(ord(c) < 32 or ord(c) == 127 or 0x80 <= ord(c) < 0xA0 or c in "\u2028\u2029" for c in text):
        return None
    cleaned = re.sub(r" {2,}", " ", unicodedata.normalize("NFKC", text)).strip()
    if not cleaned or len(cleaned) > MAX_FACT_LENGTH or cleaned.startswith(">"):
        return None
    if not all(_allowed_char(c) for c in cleaned):
        return None
    lowered = cleaned.lower()
    if any(marker in lowered for marker in _URL_MARKERS):
        return None
    if not trusted and (_PHRASES.search(cleaned) or len(cleaned) < 3 or not _REAL_WORD.search(cleaned)):
        return None
    return cleaned


def looks_like_instruction(text: str) -> bool:
    return bool(_STRONG.search(text))


def _clean_source(source: str) -> str:
    cleaned = "".join(" " if c.isspace() or not c.isprintable() else c for c in source)
    cleaned = cleaned.replace("<!--", "").replace("-->", "").replace("<", "").replace(">", "")
    cleaned = cleaned.replace(",", ";")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:MAX_SOURCE_LENGTH].strip()


@dataclass(frozen=True)
class Fact:
    text: str
    source: str
    learned_on: date | None


def _key(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


MANUAL_SOURCE = "telegram"
MIN_LABEL_LENGTH = 3
MAX_LABEL_LENGTH = 40


def fact_label(text: str) -> str | None:
    head, sep, _ = unicodedata.normalize("NFKC", text).partition(":")
    if not sep:
        return None
    label = _key(head)
    if MIN_LABEL_LENGTH <= len(label) <= MAX_LABEL_LENGTH and len(label.split()) >= 2:
        return label
    return None


def _age(fact: Fact) -> date:
    return fact.learned_on or date.min


def _dated(fact: Fact) -> str:
    return fact.learned_on.isoformat() if fact.learned_on else "undated"


class Profiles:
    def __init__(self, directory: Path, limit: int = 40,
                 today: Callable[[], date] = lambda: datetime.now(timezone.utc).date()) -> None:
        self._dir = directory
        self._limit = limit
        self._today = today
        self.last_rejected = False
        self.last_replaced: str | None = None

    def _path(self, kid: str) -> Path:
        return self._dir / f"{safe_filename(kid)}.md"

    @staticmethod
    def _parse(line: str) -> Fact | None:
        m = _LINE.match(line)
        if not m or not m.group("text").strip():
            return None
        cleaned = validate_fact(m.group("text").strip(), trusted=True)
        if cleaned is None:
            return None
        try:
            learned = date.fromisoformat(m.group("date")) if m.group("date") else None
        except ValueError:
            return None
        return Fact(cleaned, (m.group("source") or "").strip(), learned)

    def _raw_lines(self, kid: str) -> list[str]:
        path = self._path(kid)
        if not path.exists():
            return [f"# {kid}", ""]
        return path.read_text().splitlines()

    def facts(self, kid: str) -> tuple[Fact, ...]:
        path = self._path(kid)
        if not path.exists():
            return ()
        facts: list[Fact] = []
        for line in path.read_text().splitlines():
            if not line.startswith("- "):
                continue
            fact = self._parse(line)
            if fact is None:
                log.debug("dropping invalid stored fact for %s", kid)
                continue
            facts.append(fact)
        return tuple(facts)

    def add(self, kid: str, text: str, source: str, learned_on: date,
            trusted: bool = False) -> str | None:
        self.last_replaced = None
        cleaned = validate_fact(text, trusted=trusted)
        if cleaned is not None and trusted and looks_like_instruction(cleaned):
            cleaned = None
        self.last_rejected = cleaned is None
        if cleaned is None:
            log.warning("rejected fact for %s", kid)
            return None
        learned_on = min(learned_on, self._today())
        stored_source = _clean_source(source)
        with _LOCK:
            lines = self._raw_lines(kid)
            parsed = [self._parse(ln) for ln in lines]
            if any(f and _key(f.text) == _key(cleaned) for f in parsed):
                return None
            label = fact_label(cleaned)
            same = {i: f for i, f in enumerate(parsed)
                    if label and f and f.learned_on and fact_label(f.text) == label}
            if any(f.learned_on > learned_on for f in same.values()):
                log.info("dropped fact for %s: a newer %r fact is already known", kid, label)
                return None
            replaced = {i: f.text for i, f in same.items()
                        if f.source not in (MANUAL_SOURCE, stored_source)}
            new = Fact(cleaned, source, learned_on)
            lines = [ln for i, ln in enumerate(lines) if i not in replaced] + [self._format(new)]
            parsed = [f for i, f in enumerate(parsed) if i not in replaced] + [new]
            facts = [(i, f) for i, f in enumerate(parsed) if f]
            excess = len(facts) - self._limit
            if excess > 0:
                oldest = sorted(facts, key=lambda item: (_age(item[1]), item[0]))[:excess]
                evicted = {i for i, _ in oldest}
                if len(lines) - 1 in evicted:
                    log.info("dropped fact for %s: older than every fact in a full profile", kid)
                    return None
                lines = [ln for i, ln in enumerate(lines) if i not in evicted]
            self._write(kid, lines)
        if replaced:
            self.last_replaced = "; ".join(replaced.values())
            log.info("fact for %s replaced %d older %r fact(s)", kid, len(replaced), label)
        return cleaned

    def _remove_where(self, kid: str, matches) -> int:
        with _LOCK:
            if not self._path(kid).exists():
                return 0
            kept: list[str] = []
            removed = 0
            for ln in self._raw_lines(kid):
                fact = self._parse(ln)
                if fact and matches(_key(fact.text)):
                    removed += 1
                else:
                    kept.append(ln)
            if removed:
                self._write(kid, kept)
            return removed

    def remove(self, kid: str, fragment: str) -> int:
        needle = _key(fragment)
        if not needle:
            return 0
        return self._remove_where(kid, lambda key: needle in key)

    def remove_exact(self, kid: str, text: str) -> int:
        target = _key(text)
        if not target:
            return 0
        return self._remove_where(kid, lambda key: key == target)

    def _visible(self, kid: str) -> tuple[Fact, ...]:
        shown = []
        for fact in self.facts(kid):
            if looks_like_instruction(fact.text):
                log.info("hid instruction-like stored fact for %s", kid)
                continue
            shown.append(fact)
        return tuple(shown)

    def render(self, kids: tuple[str, ...]) -> str:
        blocks = []
        for kid in kids:
            facts = sorted(self._visible(kid), key=_age)
            if facts:
                blocks.append(f"{kid}:\n" + "\n".join(f"- [{_dated(f)}] {f.text}" for f in facts))
        return "\n\n".join(blocks)

    @staticmethod
    def _format(f: Fact) -> str:
        if f.learned_on:
            return f"- {f.text} <!-- {_clean_source(f.source)}, {f.learned_on.isoformat()} -->"
        return f"- {f.text}"

    def _write(self, kid: str, lines: list[str]) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        path = self._path(kid)
        fd, tmp = tempfile.mkstemp(dir=self._dir, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write("\n".join(lines) + "\n")
            os.chmod(tmp, path.stat().st_mode & 0o777 if path.exists() else 0o644)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
