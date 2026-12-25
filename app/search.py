"""Filters for the list of papers: from what a visitor typed to SQL and links.

The home page, /api/papers.json and /feed.atom take the same parameters.
"""
from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from functools import lru_cache
from typing import Any, NamedTuple
from urllib.parse import urlencode

from . import ranking

# Everything a search looks at: what the page of a paper shows. The Chinese notes are
# included, because a paper about 拨备 has no such word in its English fields.
_FIELDS = ("title", "authors", "focus", "contribution", "findings", "abstract", "teaser", "keywords", "topics", "jel_codes")
_NOTE_FIELDS = (
    "title_zh", "research_question", "core_findings", "method_and_data", "key_evidence", "contribution",
    "limitations", "implications", "key_takeaway", "thesis",
)

_INVISIBLE = re.compile(r"[\u00ad\u200b-\u200f\u2060\ufeff]")      # soft hyphens and blanks without a width
_ACCENTS = re.compile(r"[\u0300-\u036f]+")
_LOOKALIKES = {
    **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"), "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "ø": "o", "ł": "l", "đ": "d", "ı": "i", "æ": "ae", "œ": "oe",
}
_LOOKALIKE = re.compile(f"[{''.join(_LOOKALIKES)}]")
_DOTTED = re.compile(r"\b(?:[A-Z]\.)+[A-Z]\b\.?")
_ABBREVIATION = re.compile(r"(?<![A-Za-z\d])[A-Z]{2}(?=s?(?![A-Za-z\d]))")
_TERM = re.compile(r'"([^"]+)"|“([^”]+)”|「([^」]+)」|([^\s,;:/|()\[\]{}<>!?"“”，；：。！？、（）《》「」…]+)')
_LINK = re.compile(r"\S*/(?:work|working-paper-)(\d{1,5})(?!\d)\S*", re.IGNORECASE)
_NUMBER = re.compile(
    r"(?:(?:bis[\s,]+)?(?:working[\s-]+papers?|wps?)[\s,.-]*(?:(?:no|number)[\s.]*|#\s*)?|(?:no|number)[\s.]*|#\s*|work)(\d{1,5})\.?",
    re.IGNORECASE,
)
# Papers without a score have relevance 0, but that does not make them unimportant
SCORED = "(detail_fetched = 1 OR relevance_why != '')"
_JEL_CODE = re.compile(r"(?<![A-Za-z\d])[A-Za-z]\d{1,2}(?![A-Za-z\d])|^[A-Za-z]$")


def clean(text: str) -> str:
    """Text copied from a PDF or a web page often contains blanks that cannot be seen."""
    return " ".join(_INVISIBLE.sub("", text).split())


def _join_initials(text: str) -> str:
    """U.S. is read as US, and J.P. Morgan as JP Morgan."""
    return _DOTTED.sub(lambda match: match.group().replace(".", ""), text)


def fold(text: str) -> str:
    """The form that is compared: without case, accents or typographic variants."""
    if text.isascii():
        return text.lower()
    # Regular expressions: going through every character took a second for a full library
    text = _LOOKALIKE.sub(lambda match: _LOOKALIKES[match.group()], _INVISIBLE.sub("", text).casefold())
    return _ACCENTS.sub("", unicodedata.normalize("NFKD", text))


# ---------------------------------------------------------------- what a paper offers
# Parts of a note that its page does not show as text. With the numbers of related papers,
# a search for a number would also find every paper that mentions it.
_HIDDEN = {"related_series", "table", "column", "se", "sig", "unit"}


def _values(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key not in _HIDDEN:
                yield from _values(value)
    elif isinstance(node, list):
        for value in node:
            yield from _values(value)
    elif node not in (None, ""):
        yield str(node)


def _shown(field: str) -> str:
    """Lists are stored as JSON. Readers see their values, not the brackets and names around them."""
    if field[:1] in ("[", "{"):
        try:
            return ", ".join(_values(json.loads(field)))
        except ValueError:
            pass
    return field


@lru_cache(maxsize=2000)            # one entry per paper; every query of a page reads the same texts
def _searchable(fields: tuple[str | None, ...]) -> tuple[str, frozenset[str]]:
    """The folded text of a paper, and the abbreviations of two letters in it."""
    text = _join_initials("\n".join(_shown(field) for field in fields if field))
    return fold(text), frozenset(_ABBREVIATION.findall(text))


# ---------------------------------------------------------------- what a query asks for
_START, _END = r"(?<![a-z\d])", r"(?![a-z\d])"
_REST = r"[a-z\d]*"
_GAP = r"[^\w\n]"                   # between two words: blanks, hyphens, a comma


class Term(NamedTuple):
    literal: str                                # has to be in the text; quick to check
    pattern: re.Pattern[str] | None = None      # and has to stand there like this
    abbreviation: str = ""                      # found in capitals only: "US", not "us"

    def found(self, text: str, abbreviations: frozenset[str]) -> bool:
        if self.abbreviation:
            return self.abbreviation in abbreviations
        return self.literal in text and (self.pattern is None or self.pattern.search(text) is not None)


def _forms(word: str) -> tuple[str, str]:
    """The part of a word that stays the same, and a pattern for its endings.

    "bank" also finds "banks" and "banking". A long word finds everything that starts with it,
    such as "crypto" the "cryptoassets"; for a short one that is too much: "repo" is no "report".
    """
    if not re.fullmatch("[a-z]+", word):
        return word, _REST if re.search("[a-z]", word) else ""      # E5 finds E52, but 19 does not find 1990
    if len(word) < 3:
        return word, ""
    if len(word) > 4:                                               # a plural is looked up as its singular
        if word.endswith("ies"):
            word = word[:-3] + "y"
        elif re.search("(?:ss|sh|ch|x|z)es$", word):
            word = word[:-2]
        elif re.search("[^suia]s$", word) and not word.endswith("ses"):
            word = word[:-1]
    rest = _REST if len(word) > 4 else ""
    if re.search("[^aeiou]y$", word):
        return word[:-1], f"(?:y{rest}|ie[sd])"                     # policy, policies
    if re.search("(?:is|ses)$", word) and rest:
        return word[:-2], f"(?:[ie]s|e{_REST})"                     # crisis, crises; also cases
    if word.endswith("ium") and rest:
        return word[:-2], f"(?:um{rest}|a)"                         # premium, premia
    if re.search("[^e]e$", word):
        return word[:-1], f"(?:e{rest}|e[sd]|ings?)"                # hedge, hedged, hedging
    if rest:
        return word, rest
    double = f"{word[-1]}?" if word[-1] not in "aeiouwxy" else ""
    return word, f"(?:e?s|{double}(?:ed|ings?))?"                   # swap, swaps, swapped


def _starred(word: str) -> str:
    """A pattern for a word in which each * stands for any letters and digits.

    The first place that fits is final for every * but the last. It is as good as any other,
    and trying them all took so long for a query like a*a*a*a*a* that the whole service hung.
    """
    if word == "*":
        return r"[a-z\d]+"
    first, *rest = [re.escape(piece) for piece in word.split("*")]
    return first + "".join(f"(?>{_REST}?{piece})" for piece in rest[:-1]) + "".join(_REST + piece for piece in rest[-1:])


def _term(text: str, *, exact: bool, capitals: bool) -> Term | None:
    """One word of a query, or the words between two quotes."""
    if not any(char.isalnum() for char in text):
        return None
    parts = re.findall(r"[\w*]+", re.sub(r"\*+", "*", text))
    if len(parts) == 1 and capitals and (short := _ABBREVIATION.fullmatch(parts[0].removesuffix("s"))):
        return Term("", abbreviation=short.group())
    if not exact:
        parts = [re.sub("^([A-Z]{2,})s$", r"\1", part) for part in parts]       # SMEs, ETFs
    words = [fold(part) for part in parts]
    while words[0] == "*":                  # any word before or after the others says nothing
        words.pop(0)
    while words[-1] == "*":
        words.pop()
    literals = [max(word.split("*"), key=len) for word in words]
    patterns = [_starred(word) for word in words]
    if not exact and "*" not in words[-1]:
        literals[-1], ending = _forms(words[-1])
        patterns[-1] = re.escape(literals[-1]) + ending
    elif not exact:
        patterns[-1] += "(?:e?s)?"                                  # *coin: also stablecoins
    pattern = patterns[0]
    for before, word, after in zip(words, words[1:], patterns[1:]):
        # "co-movement" is also written as one word, but 3.5 is not 35. And where a * ends
        # has to be clear, or there are too many ways to divide a word among them
        together = not exact and "*" not in (before[-1:], word[:1]) and not (before[-1:].isdigit() and word[:1].isdigit())
        pattern += _GAP + ("*" if together else "+") + after
    # Chinese is written without blanks, so a word can start and end anywhere
    start = _START if words[0][:1].isascii() else ""
    return Term(max(literals, key=len), re.compile(start + pattern + (_END if words[-1][-1:].isascii() else "")))


@lru_cache(maxsize=256)
def terms(query: str) -> tuple[Term, ...]:
    """The words and quoted phrases of a query. A paper has to contain all of them."""
    query = _join_initials(clean(query))
    # Capitals mean something unless everything is written in them
    capitals = not (query.isupper() and re.search("[A-Z]{5}", query))
    found = []
    for match in _TERM.finditer(query):
        word = match.group(4)
        text = word if word is not None else match.group(match.lastindex or 0)
        if word is not None:
            text = re.sub(r"['’]s$", "", text)
        if term := _term(text, exact=word is None, capitals=capitals):
            found.append(term)
    # Only signs, such as "%": look for them as they are instead of listing everything
    return tuple(dict.fromkeys(found)) or ((Term(fold(query)),) if query else ())


def _matches(query: str, series: str, *fields: str | None) -> bool:
    wanted = clean(query)
    if number := _NUMBER.fullmatch(wanted) or _LINK.fullmatch(wanted):      # "No 1404", "WP1404", a link to BIS
        return series == number.group(1).lstrip("0")
    text, abbreviations = _searchable(fields)
    return all(term.found(text, abbreviations) or term.literal == series for term in terms(query))


def register(conn: sqlite3.Connection) -> None:
    """Make the search available in SQL. One call per paper is enough for all words."""
    conn.create_function("matches", -1, _matches, deterministic=True)


def jel_code(label: str) -> str:
    """The code in a JEL label such as "G21 - Banks; Mortgages". Some labels are too long for a link."""
    codes = _JEL_CODE.findall(label)
    return codes[0] if codes else label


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
            notes = ", ".join(f"(SELECT s.{name} FROM summaries s WHERE s.series = papers.series)" for name in _NOTE_FIELDS)
            sql.append(f"matches(?, papers.series, {', '.join(f'papers.{name}' for name in _FIELDS)}, {notes})")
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
            sql.append(f"{SCORED} AND relevance >= ?")
            args.append(low)
            if high is not None:
                sql.append("relevance < ?")
                args.append(high)

        if self.view == "scored":
            sql.append("detail_fetched = 1")
        elif self.view == "zh":
            sql.append("EXISTS (SELECT 1 FROM summaries s WHERE s.series = papers.series)")
        return "".join(f" AND {condition}" for condition in sql), args
