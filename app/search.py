"""Filters for the list of papers: from what a visitor typed to SQL and links.

The home page, /api/papers.json and /feed.atom take the same parameters.
"""
from __future__ import annotations

import re
import sqlite3
import unicodedata
from dataclasses import asdict, dataclass
from functools import lru_cache
from typing import Any
from urllib.parse import urlencode

from . import ranking

# Everything a search looks at. The Chinese notes are included: a paper about 拨备 has no
# such word in its English fields.
_FIELDS = ("title", "authors", "focus", "contribution", "findings", "abstract", "teaser", "keywords", "topics", "jel_codes")
_NOTE_FIELDS = ("title_zh", "research_question", "key_takeaway", "key_evidence", "limitations", "implications", "core_findings")

_INVISIBLE = re.compile(r"[\u200b-\u200f\u2060\ufeff]")
_ACCENTS = re.compile(r"[\u0300-\u036f]+")
_LOOKALIKES = {
    **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"), "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "ø": "o", "ł": "l", "đ": "d", "ı": "i", "æ": "ae", "œ": "oe",
}
_LOOKALIKE = re.compile(f"[{''.join(_LOOKALIKES)}]")
_TERM = re.compile(r'"([^"]+)"|“([^”]+)”|「([^」]+)」|(\S+)')
_PUNCTUATION = ",;:.!?()[]{}\"'“”‘’「」，；：。！？（）、"
_SERIES = re.compile(r"(?:bis\s+)?(?:working\s+papers?\s*)?(?:wp|no\.?|#)\s*(\d{1,5})", re.IGNORECASE)
_JEL_CODE = re.compile(r"(?<![A-Za-z\d])[A-Za-z]\d{1,2}(?![A-Za-z\d])|^[A-Za-z]$")


def clean(text: str) -> str:
    """Text copied from a PDF or a web page often contains blanks that cannot be seen."""
    return " ".join(_INVISIBLE.sub("", text).split())


@lru_cache(maxsize=2000)            # one entry per paper; the list and its count read the same texts
def fold(text: str) -> str:
    """The form that is compared: without case, accents or typographic variants."""
    if text.isascii():
        return text.lower()
    # Regular expressions: going through every character took a second for a full library
    text = _LOOKALIKE.sub(lambda match: _LOOKALIKES[match.group()], text.casefold())
    return _ACCENTS.sub("", unicodedata.normalize("NFKD", text))


@lru_cache(maxsize=256)
def terms(query: str) -> tuple[str, ...]:
    """The words and quoted phrases of a query, folded. A paper has to contain all of them."""
    query = clean(query)
    found = []
    for match in _TERM.finditer(query):
        word = match.group(4)
        text = word.strip(_PUNCTUATION) if word is not None else match.group(match.lastindex or 0).strip()
        if any(char.isalnum() for char in text):
            found.append(fold(text))
    # Only signs, such as "%": look for them as they are instead of listing everything
    return tuple(dict.fromkeys(found)) or ((fold(query),) if query else ())


def _matches(query: str, series: str, *fields: str | None) -> bool:
    if number := _SERIES.fullmatch(clean(query)):           # "No 1404", "WP1404"
        return series == number.group(1).lstrip("0")
    text = fold("\n".join(field for field in fields if field))
    return all(term == series or term in text for term in terms(query))


def register(conn: sqlite3.Connection) -> None:
    """Make the search available in SQL. One call per paper is enough for all words."""
    conn.create_function("matches", -1, _matches, deterministic=True)


def _like(text: str) -> str:
    """A LIKE pattern for text that may itself contain % or _"""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass(frozen=True)
class Filters:
    q: str = ""             # words and "quoted phrases"; all have to appear
    jel: str = ""           # codes or the start of codes: "E5" finds E52 and E58
    year: str = ""
    topic: str = ""         # one of the topics BIS assigns
    tier: str = ""          # high | medium | low
    view: str = ""          # scored: with an abstract; zh: with Chinese notes
    sort: str = "date"      # date | relevance

    @property
    def active(self) -> bool:
        return any((self.q, self.jel, self.year, self.topic, self.tier, self.view))

    def link(self, path: str = "/", **changes: Any) -> str:
        """The same list with some parameters changed."""
        values = {**asdict(self), **changes}
        query = urlencode({key: value for key, value in values.items() if value and (key, value) != ("sort", "date")})
        return f"{path}?{query}" if query else path

    def where(self) -> tuple[str, list[Any]]:
        """Conditions for `SELECT ... FROM papers`, each starting with AND, and their values."""
        sql: list[str] = []
        args: list[Any] = []

        if clean(self.q):
            notes = " || ' ' || ".join(f"coalesce(s.{name}, '')" for name in _NOTE_FIELDS)
            sql.append(
                f"matches(?, papers.series, {', '.join(_FIELDS)},"
                f" (SELECT {notes} FROM summaries s WHERE s.series = papers.series))"
            )
            args.append(self.q)

        if jel := clean(self.jel):
            # Codes win over the label next to them: "G21 - Banks; Mortgages" means G21
            codes = [code.upper() for code in _JEL_CODE.findall(jel)]
            for pattern in [f'%"{code}%' for code in codes] or [f"%{_like(jel)}%"]:
                sql.append("jel_codes LIKE ? ESCAPE '\\'")
                args.append(pattern)

        if self.year:
            sql.append("substr(pub_date, 1, 4) = ?")
            args.append(self.year)

        if self.topic:
            sql.append(
                "EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(papers.topics) THEN papers.topics ELSE '[]' END) t"
                " WHERE t.value = ? COLLATE NOCASE)"
            )
            args.append(clean(self.topic))

        if self.tier:
            rules = ranking.current()
            low, high = {"high": (rules.high, None), "medium": (rules.medium, rules.high), "low": (0, rules.medium)}[self.tier]
            sql.append("(detail_fetched = 1 OR relevance_why != '') AND relevance >= ?")       # not the unscored ones
            args.append(low)
            if high is not None:
                sql.append("relevance < ?")
                args.append(high)

        if self.view == "scored":
            sql.append("detail_fetched = 1")
        elif self.view == "zh":
            sql.append("EXISTS (SELECT 1 FROM summaries s WHERE s.series = papers.series)")
        return "".join(f" AND {condition}" for condition in sql), args
