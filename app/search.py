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
from urllib.parse import urlencode, urlsplit

from . import ranking

# Everything a search looks at: what the page of a paper shows. The Chinese notes are
# included, because a paper about 拨备 has no such word in its English fields.
_FIELDS = ("title", "authors", "focus", "contribution", "findings", "abstract", "teaser", "keywords", "topics", "jel_codes")
_NOTE_FIELDS = (
    "title_zh", "research_question", "core_findings", "method_and_data", "key_evidence", "contribution",
    "limitations", "implications", "key_takeaway", "thesis", "review",
)

_INVISIBLE = re.compile(r"[\u00ad\u200b-\u200f\u2060\ufeff]")      # soft hyphens and blanks without a width
_ACCENTS = re.compile(r"[\u0300-\u036f]+")
_LOOKALIKES = {
    **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"), "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2217": "*",
    "ø": "o", "ł": "l", "đ": "d", "ı": "i", "æ": "ae", "œ": "oe",
}
_LOOKALIKE = re.compile(f"[{''.join(_LOOKALIKES)}]")
# British and American spellings, where the text of a paper and a query may differ. Both are changed
# in the same way, so it does no harm that this also makes "sise" of a size.
_SPELLINGS = (
    ("iz", "is"), ("yz", "ys"), ("labour", "labor"), ("haviour", "havior"), ("favour", "favor"), ("neighbour", "neighbor"), ("colour", "color"),
    ("harbour", "harbor"), ("honour", "honor"), ("rumour", "rumor"), ("rigour", "rigor"), ("endeavour", "endeavor"), ("centred", "centered"),
    ("centre", "center"), ("programme", "program"), ("defence", "defense"), ("licence", "license"), ("offence", "offense"),
    ("judgement", "judgment"), ("ageing", "aging"),
    *((f"{stem}l{end}", f"{stem}{end}") for stem in ("model", "signal", "label", "channel", "cancel", "level", "travel", "fuel")
      for end in ("ed", "er", "ing")),
)
_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ø": "oe", "å": "aa"})
_DOTTED = re.compile(r"\b(?:[A-Z]\.)+[A-Z]\b\.?")
_ABBREVIATION = re.compile(r"(?<![A-Za-z\d])[A-Z]{2}(?=s?(?![A-Za-z\d]))")
# In a query, "et al." and the "JEL" in front of a code say nothing about the text of a paper
_TERM = re.compile(
    r'"([^"]+)"|“([^”]+)”|「([^」]+)」|\b(?i:et\.?\s+al\b\.?|jel(?:\s+codes?)?:?\s+(?=[a-z]\d))'
    r'|([^\s,;:/|()\[\]{}<>!?"“”，；：。！？、（）《》「」…]+)'
)
_QUERY_INITIALS = re.compile(r"(?<![^\W_])(?:[^\W\d_]\.-?)+[^\W\d_](?![^\W_])\.?")
# Borio和Drehmann, Borio等, 2014年
_CHINESE_LINK = re.compile(r"(?<=[A-Za-z])(?:[和与及]|等人?)(?=[A-Za-z\d]|$)|(?<=\d{4})年$")
_LINK = re.compile(r"\S*/(?:work|working-paper-)(\d{1,5})(?!\d)\S*", re.IGNORECASE)
_NUMBER = re.compile(
    r"(?:(?:bis[\s,]+)?(?:working[\s-]+papers?|wps?)[\s,.-]*(?:(?:no|nr|number)[\s.]*|#\s*)?|(?:no|nr|number)[\s.]*|#\s*|work)"
    r"(\d{1,5})(?:\.(?:pdf|html?))?\.?",
    re.IGNORECASE,
)
_CITED = re.compile(r"\bbis\s+working\s+papers?[\s,]*(?:no|nr|number|#)[\s.]*(\d{1,5})(?!\d)", re.IGNORECASE)
# Papers without a score have relevance 0, but that does not make them unimportant
SCORED = "(detail_fetched = 1 OR relevance_why != '')"
_JEL_CODE = re.compile(r"(?<![A-Za-z\d])[A-Za-z]\d{1,2}(?![A-Za-z\d])|^[A-Za-z]$")


def clean(text: str) -> str:
    """Text copied from a PDF or a web page often contains blanks that cannot be seen, and accents next to their letter."""
    return " ".join(unicodedata.normalize("NFC", _INVISIBLE.sub("", text)).split())


def _join_initials(text: str, dotted: re.Pattern[str] = _DOTTED) -> str:
    """U.S. is read as US, and J.P. Morgan as JP Morgan. In a query, so are u.s. and J.-P."""
    return dotted.sub(lambda match: re.sub("[.-]", "", match.group()).upper(), text)


def fold(text: str) -> str:
    """The form that is compared: without case, accents or typographic variants."""
    if text.isascii():
        return text.lower()
    # Regular expressions: going through every character took a second for a full library
    text = _LOOKALIKE.sub(lambda match: _LOOKALIKES[match.group()], _INVISIBLE.sub("", text).casefold())
    return _ACCENTS.sub("", unicodedata.normalize("NFKD", text))


def _plain(text: str) -> str:
    """Folded, and with one spelling for words that have two."""
    text = fold(text)
    for british, american in _SPELLINGS:
        text = text.replace(british, american)
    return text


# ---------------------------------------------------------------- what a paper offers
# Parts of a note that its page does not show as text. With the numbers of related papers,
# a search for a number would also find every paper that mentions it.
_HIDDEN = {"related_series", "table", "column", "se", "sig", "unit", "status", "rounds", "checked_at"}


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


class Paper(NamedTuple):
    text: str                           # everything that can be searched, folded
    abbreviations: frozenset[str]       # those of two letters
    authors: str


@lru_cache(maxsize=2000)            # one entry per paper; every query of a page reads the same texts
def _searchable(fields: tuple[str | None, ...]) -> Paper:
    """What a search looks at.

    Short names of authors count as abbreviations, because names are often written in capitals: DONG HE.
    """
    text = _join_initials("\n".join(_shown(field) for field in fields if field))
    authors = _shown("".join(field or "" for field in fields[1:2]))
    names = re.findall("(?<![A-Za-z])[A-Z][a-z](?![A-Za-z])", authors)
    folded = _plain(text)
    # Other ways to write the same: "passthrough" for pass-through; Hoerdahl for Hördahl, and Dörr for Doerr
    also = {word.replace("-", "") for word in re.findall(r"(?<![a-z\d])[a-z]+(?:-[a-z\d]+)+", folded)}
    for name in re.findall(r"\w+", authors.lower()):
        spelled_out = name.translate(_UMLAUTS)
        also.add(_plain(spelled_out if spelled_out != name else re.sub("(?<=[aou])e", "", name)))
    return Paper("\n".join([folded, *also]), frozenset([*_ABBREVIATION.findall(text), *(name.upper() for name in names)]), _plain(authors))


# ---------------------------------------------------------------- what a query asks for
_START, _END = r"(?<![a-z\d])", r"(?![a-z\d])"
_REST = r"[a-z\d]*"
_GAP = r"[^\w\n]"                   # between two words: blanks, hyphens, a comma


class Term(NamedTuple):
    literal: str                                # has to be in the text; quick to check
    pattern: re.Pattern[str] | None = None      # and has to stand there like this
    abbreviation: str = ""                      # found in capitals only: "US", not "us"
    number: str = ""                            # also finds the paper with this number, and those of this year
    authors: re.Pattern[str] | None = None      # or the names of the authors look like this

    def found(self, paper: Paper) -> bool:
        if self.abbreviation:
            there = self.abbreviation in paper.abbreviations
        else:
            there = self.literal in paper.text and (self.pattern is None or self.pattern.search(paper.text) is not None)
        return there or self.authors is not None and self.authors.search(paper.authors) is not None


def _forms(word: str) -> tuple[str, str]:
    """The part of a word that stays the same, and a pattern for its endings.

    "bank" also finds "banks" and "banking". A long word finds everything that starts with it,
    such as "crypto" the "cryptoassets"; for a short one that is too much: "repo" is no "report".
    """
    if not re.fullmatch("[a-z]+", word):
        return word, _REST if re.search("[a-z]", word) else ""      # E5 finds E52, but 19 does not find 1990
    if len(word) < 3:
        return word, ""
    if len(word) < 5:
        return _inflected(word, "")
    singular = word
    if word == "theses":                                            # not "these"
        singular = "thesis"
    elif word.endswith("ies"):
        singular = word[:-3] + "y"
    elif re.search("(?:ss|sh|ch|x|z)es$", word):
        singular = word[:-2]
    elif re.search("[^suia]s$", word):
        singular = word[:-1]
    stem, endings = _inflected(singular, _REST if len(singular) > 4 else "")
    if word.endswith("ses"):
        endings += "|is"                                            # crises, crisis
    return stem, f"(?:{endings}|{word[len(stem):]}{_REST})"         # "inves" is no plural, but a start


def _inflected(word: str, rest: str) -> tuple[str, str]:
    """A singular without its last letters, and what can follow. rest: what can follow the whole word."""
    if re.search("[^aeiou]y$", word):
        return word[:-1], f"(?:y{rest}|ie[sd])"                     # policy, policies
    if word.endswith("is") and rest:
        return word[:-2], "[ie]s"                                   # crisis, crises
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
    if re.fullmatch(r"[a-z]\*", word):
        return word[0] + r"\*"                  # r*, the natural rate of interest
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
    words = [_plain(part) for part in parts]
    while words[0] == "*":                  # any word before or after the others says nothing
        words.pop(0)
    while words[-1] == "*":
        words.pop()
    literals = [max(word.split("*"), key=len) for word in words]
    patterns = [_starred(word) for word in words]
    if exact:
        pass
    elif "*" in words[-1] or re.fullmatch("[A-Z]{2}", parts[-1]):
        patterns[-1] += "(?:e?s)?"                                  # *coin: also stablecoins; CB-LM: also CB-LMs
    elif words == [words[0][:1]]:
        patterns[-1] += _REST                                       # C. Borio is Claudio Borio
    else:
        literals[-1], ending = _forms(words[-1])
        patterns[-1] = re.escape(literals[-1]) + ending
    pattern = patterns[0]
    for before, word, after in zip(words, words[1:], patterns[1:]):
        # "co-movement" is also written as one word, but 3.5 is not 35 and M&A is not the name Ma.
        # And where a * ends has to be clear, or there are too many ways to divide a word among them
        together = not (exact or "*" in (before[-1:], word[:1]) or len(before) == len(word) == 1
                        or before[-1:].isdigit() and word[:1].isdigit())
        pattern += _GAP + ("*" if together else "+") + after
    # Chinese is written without blanks, so a word can start and end anywhere
    start = _START if words[0][:1].isascii() else ""
    return Term(max(literals, key=len), re.compile(start + pattern + (_END if words[-1][-1:].isascii() else "")),
                number=words[0].lstrip("0") if len(words) == 1 and words[0].isdigit() else "")


def _authors(word: str, beside: list[str]) -> re.Pattern[str] | None:
    """Two ways to write authors that differ from their names in the text: HS Shin, and Borio-Drehmann."""
    if re.fullmatch("[a-z]{2,3}", word):
        if last_names := "|".join(name for name in beside if re.fullmatch("[a-z][a-z'-]+", name)):
            first_names = r"[a-z']*[ .-]+".join(word)
            return re.compile(f"{_START}{first_names}[^,]*[ -](?:{last_names}){_END}")
    elif re.fullmatch("[a-z']{2,}(?:-[a-z']{2,})+", word):
        return re.compile("^" + "".join(f"(?=.*{_START}{name}{_END})" for name in word.split("-")))
    return None


def _words(query: str) -> Iterator[tuple[str, bool]]:
    """The words of a query that say something, and whether they were in quotes."""
    for match in _TERM.finditer(query):
        if match.lastindex == 4:
            for word in _CHINESE_LINK.split(match[4]):
                word = re.sub(r"['’]s$", "", re.sub(r"^((?:19|20)\d\d)[a-d]$", r"\1", word))      # China's; Borio (2014a)
                if word and word.lower() != "and":
                    yield word, False
        elif match.lastindex:
            yield match[match.lastindex], True


@lru_cache(maxsize=256)
def terms(query: str) -> tuple[Term, ...]:
    """The words and quoted phrases of a query. A paper has to contain all of them."""
    # Copied from a PDF: "evid- ence" at the end of a line. But not "short- and long-term"
    query = re.sub(r"(?<=[^\W\d_])- (?!(?:and|or|to)\b)(?=[^\W\d_])", "", clean(query))
    query = _join_initials(query, _QUERY_INITIALS)
    # Capitals mean something unless everything is written in them
    capitals = not (query.isupper() and re.search("[A-Z]{5}", query))
    words = list(_words(query))
    if len(words) > 3 and not words[-1][1]:
        words[-1] = re.sub(r"(?<=[A-Za-z]{4})\d$", "", words[-1][0]), False        # a title with the number of its footnote
    plain = ["", *("" if quoted else _plain(word) for word, quoted in words), ""]
    found = []
    for position, (word, quoted) in enumerate(words, start=1):
        if term := _term(word, exact=quoted, capitals=capitals):
            found.append(term._replace(authors=_authors(plain[position], [plain[position - 1], plain[position + 1]])))
    # Only signs, such as "%": look for them as they are instead of listing everything
    return tuple(dict.fromkeys(found)) or ((Term(_plain(query)),) if query else ())


@lru_cache(maxsize=256)
def _numbers(query: str) -> frozenset[str]:
    """The papers that a query names: "No 1404", "WP1404", a link to BIS, or a citation with the number in it."""
    query = clean(query)
    named = _NUMBER.fullmatch(query) or _LINK.fullmatch(query)
    return frozenset(number.lstrip("0") for number in ([named[1]] if named else _CITED.findall(query)))


def _matches(query: str, series: str, date: str | None, *fields: str | None) -> bool:
    if numbers := _numbers(query):
        return series in numbers
    paper = _searchable(fields)
    return all(term.found(paper) or term.number and term.number in (series, (date or "")[:4]) for term in terms(query))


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
            sql.append(f"(matches(?, papers.series, papers.pub_date, {', '.join(f'papers.{name}' for name in _FIELDS)}, {notes})"
                       " OR abstract_url LIKE ? ESCAPE '\\')")
            # A few pages of BIS have no number in their address
            page = urlsplit(clean(self.q)).path.rstrip("/").removesuffix(".pdf") if "bis.org/" in self.q else ""
            args += [self.q, f"%{_like(page)}" if page else None]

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
