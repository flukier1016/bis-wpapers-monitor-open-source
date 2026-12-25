"""Ranking rules: what counts, how much, and where the rules come from.

app/ranking.toml holds the built-in rules and explains every setting. A copy in the
data directory, or the file named by RANKING_FILE, replaces them. scoring.py applies
the rules; this module only reads and checks them.

A custom file with a mistake is rejected as a whole. Using half of it would produce a
ranking that nobody asked for, so the built-in rules stay in place and `error()` says
what to fix; the website shows that text.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import tomllib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

from . import config
from .i18n import _

log = logging.getLogger(__name__)

BUILT_IN = Path(__file__).with_name("ranking.toml")
FILE_NAME = "ranking.toml"

# No number in the file may be larger. Far above any useful value, and low enough
# that no sum of points leaves the range of an SQLite integer.
LIMIT = 10_000

# setting -> type; None marks a table of weights
_SETTINGS: dict[str, dict[str, Any]] = {
    "tiers": {"high": int, "medium": int},
    "jel": {"max_groups": int, "max_points": int, "weights": None},
    "topics": {"title": float, "keywords": float, "text": float, "ignore": list, "weights": None},
    "structure": {"findings": int, "contribution": int, "abstract": int},
    "length": {"short_pages": int, "short_points": int, "long_pages": int, "long_points": int},
}
_JEL_PREFIX = re.compile(r"[A-Z]\d{0,2}")
_LETTERS = r"[^\W_]"


class RulesError(ValueError):
    """The file cannot be used. The message is meant for the person who wrote it."""


@dataclass(frozen=True)
class Rules:
    description: str
    high: int
    medium: int
    jel_max_groups: int
    jel_max_points: int
    jel: dict[str, int]
    in_title: float
    in_keywords: float
    in_text: float
    ignore: tuple[str, ...]
    topics: dict[str, int]
    structure: dict[str, int]
    short_pages: int
    short_points: int
    long_pages: int
    long_points: int

    @cached_property
    def _patterns(self) -> list[tuple[str, int, re.Pattern[str]]]:
        """Terms with the largest weight first, so that reasons list what mattered most."""
        ordered = sorted(self.topics.items(), key=lambda item: -item[1])
        return [(term, weight, term_pattern(term)) for term, weight in ordered]

    @cached_property
    def _ignored(self) -> list[re.Pattern[str]]:
        return [term_pattern(term) for term in self.ignore]

    def without_ignored(self, text: str) -> str:
        for pattern in self._ignored:
            # Not a space: the words on both sides must not form a new phrase
            text = pattern.sub(" | ", text)
        return text

    def terms(self) -> Iterator[tuple[str, int, re.Pattern[str]]]:
        yield from self._patterns

    def jel_weight(self, code: str) -> tuple[str, int]:
        """The longest listed prefix of a JEL code and its weight; ("", 0) if none is listed."""
        for length in range(len(code), 0, -1):
            if code[:length] in self.jel:
                return code[:length], self.jel[code[:length]]
        return "", 0


# ---------------------------------------------------------------- terms
_GAP = r"[\s\-\u2010-\u2015]+"       # between the words of a term: spaces and every kind of hyphen


def _words(term: str) -> list[str]:
    return [word for word in re.split(_GAP, term) if word]


def _same(term: str) -> str:
    """Terms with the same result here find the same words, so only one of them may be listed."""
    return " ".join(_words(term)).casefold()


def _wildcards(text: str) -> str:
    return re.escape(text).replace(r"\*", f"{_LETTERS}*")


def _word_pattern(word: str) -> str:
    return f"{_LETTERS}+" if word == "*" else _wildcards(word)          # a lone "*" is one whole word


def _with_plural(word: str) -> str:
    """Regex for the last word of a term and its plural."""
    head, star, stem = word.rpartition("*")
    if len(stem) < 3:
        return _word_pattern(word)                                      # "US" must not find "uses"
    start = _wildcards(head + star)
    if stem.lower().endswith("ium"):
        return start + re.escape(stem[:-2]) + "(?:um|ums|a)"            # premium, premiums, premia
    if re.search(r"[^aeiou]y$", stem, re.IGNORECASE):
        return start + re.escape(stem[:-1]) + "(?:y|ies)"               # currency, currencies
    if stem.lower().endswith("is"):
        return start + re.escape(stem[:-2]) + "(?:is|es)"               # crisis, crises
    if re.search(r"(?:s|x|z|ch|sh)$", stem, re.IGNORECASE):
        return start + re.escape(stem) + "(?:es)?"                      # tax, taxes
    return start + re.escape(stem) + ("(?:e?s)?" if stem[-1] in "oO" else "s?")         # embargoes, repos, bonds


def term_pattern(term: str) -> re.Pattern[str]:
    """Match a term as whole words, whatever the case, hyphenation or a plural at the end.

    Plain substring search counted "repo" in "reported" and "spread" in "widespread".
    A term in capitals finds only capitals; otherwise "US" would find "us".
    """
    words = _words(term)
    parts = [_word_pattern(word) for word in words[:-1]] + [_with_plural(words[-1])]
    return re.compile(
        rf"(?<!{_LETTERS}){_GAP.join(parts)}(?!{_LETTERS})", 0 if term.isupper() else re.IGNORECASE
    )


def plain_term(term: str) -> str:
    """A term as shown to readers, without the wildcard."""
    return " ".join(term.replace("*", " ").split())


# ---------------------------------------------------------------- reading a file
def _number(name: str, value: Any, kind: type) -> int | float:
    # isfinite is for floats only: it cannot take an integer of 400 digits
    if isinstance(value, bool) or not isinstance(value, (int, float)) or (isinstance(value, float) and not math.isfinite(value)):
        raise RulesError(_("{name} must be a number, not {value}").format(name=name, value=json.dumps(value, default=str)))
    if abs(value) > LIMIT:
        raise RulesError(_("{name} must be between -{limit} and {limit}").format(name=name, limit=LIMIT))
    if kind is int and value != int(value):
        raise RulesError(_("{name} must be a whole number, not {value}").format(name=name, value=value))
    return kind(value)


def _weights(name: str, value: Any) -> dict[str, int]:
    if not isinstance(value, dict):
        raise RulesError(_("[{name}] must be a table of weights").format(name=name))
    out: dict[str, int] = {}
    for key, weight in value.items():
        out[key] = int(_number(f"[{name}] {key}", weight, int))
    return out


def _refuse_duplicates(keys: Iterable[str], same: Callable[[str], str]) -> None:
    """Two spellings of one entry would count twice, or one would silently win."""
    seen: dict[str, str] = {}
    for key in keys:
        if first := seen.get(same(key)):
            raise RulesError(_("“{first}” and “{second}” are the same entry; keep one").format(first=first, second=key))
        seen[same(key)] = key


def _merge(custom: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    """`custom` over `base`, after checking that every setting exists."""
    merged = {key: dict(value) if isinstance(value, dict) else value for key, value in base.items()}
    for section, content in custom.items():
        if section == "description":
            if not isinstance(content, str):
                raise RulesError(_("{name} must be text in quotes").format(name="description"))
            merged[section] = content
            continue
        if section not in _SETTINGS or not isinstance(content, dict):
            raise RulesError(_("Unknown setting: {name}").format(name=section))
        for key, value in content.items():
            if key not in _SETTINGS[section]:
                raise RulesError(_("Unknown setting: {name}").format(name=f"[{section}] {key}"))
            merged[section][key] = value
    return merged


def parse(text: str, base: dict[str, Any] | None = None) -> Rules:
    """Rules from TOML text; settings that are left out come from `base`."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise RulesError(_("The file is not valid TOML: {error}").format(error=exc)) from exc
    if base is not None:
        data = _merge(data, base)

    values: dict[str, dict[str, Any]] = {}
    for section, settings in _SETTINGS.items():
        values[section] = {}
        for key, kind in settings.items():
            value = data[section][key]
            name = f"[{section}] {key}"
            if kind is None:
                values[section][key] = _weights(f"{section}.{key}", value)
            elif kind is list:
                if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                    raise RulesError(_("{name} must be a list of phrases in quotes").format(name=name))
                values[section][key] = tuple(value)
            else:
                values[section][key] = _number(name, value, kind)

    tiers, jel, topics, length = (values[name] for name in ("tiers", "jel", "topics", "length"))
    _refuse_duplicates(jel["weights"], lambda code: code.strip().upper())
    codes = {code.strip().upper(): weight for code, weight in jel["weights"].items()}
    for code in codes:
        if not _JEL_PREFIX.fullmatch(code):
            raise RulesError(_("{code} is not a JEL code; write E, E4 or E43").format(code=code))
    for term in (*topics["weights"], *topics["ignore"]):
        if not re.search(_LETTERS, term):
            raise RulesError(_("“{term}” has no letters or numbers").format(term=term))
    _refuse_duplicates(topics["weights"], _same)
    if not tiers["high"] > tiers["medium"] > 0:
        raise RulesError(_("[tiers] high must be greater than medium, and medium greater than 0"))
    if length["long_pages"] < length["short_pages"]:
        raise RulesError(_("[length] long_pages must not be less than short_pages"))
    for name in ("title", "keywords", "text"):
        if topics[name] < 0:
            raise RulesError(_("[topics] {name} must not be negative; use a negative weight instead").format(name=name))

    return Rules(
        description=data["description"].strip(),
        high=tiers["high"], medium=tiers["medium"],
        jel_max_groups=max(jel["max_groups"], 0), jel_max_points=max(jel["max_points"], 0), jel=codes,
        in_title=topics["title"], in_keywords=topics["keywords"], in_text=topics["text"],
        ignore=topics["ignore"], topics={term.strip(): weight for term, weight in topics["weights"].items()},
        structure=values["structure"],
        short_pages=length["short_pages"], short_points=length["short_points"],
        long_pages=length["long_pages"], long_points=length["long_points"],
    )


def read(path: Path) -> Rules:
    """Rules from a custom file. Raises RulesError with a message for its author."""
    try:
        text = path.read_text(encoding="utf-8-sig")         # some editors put a BOM in front
    except FileNotFoundError as exc:
        raise RulesError(_("The file does not exist")) from exc
    except (OSError, UnicodeDecodeError) as exc:
        # Not str(exc), which names the full path; the message is shown on a public page
        reason = getattr(exc, "strerror", None) or getattr(exc, "reason", "")
        raise RulesError(_("The file cannot be read: {error}").format(error=reason)) from exc
    return parse(text, tomllib.loads(BUILT_IN.read_text(encoding="utf-8")))


# ---------------------------------------------------------------- rules in use
@dataclass(frozen=True)
class _State:
    rules: Rules
    path: str = ""       # the custom file, "" for the built-in rules
    error: str = ""      # why the custom file is not in use


_state: _State | None = None


def custom_path() -> Path | None:
    """The file that should be used instead of the built-in rules, if there is one."""
    if config.RANKING_FILE:
        return Path(config.RANKING_FILE)
    path = config.DATA_DIR / FILE_NAME
    # A folder or a broken link of that name counts: it must be reported, not passed over
    return path if os.path.lexists(path) else None


def load() -> Rules:
    """Read the rules again. Called at startup; `current()` calls it when nothing is loaded."""
    global _state
    built_in = parse(BUILT_IN.read_text(encoding="utf-8"))
    path = custom_path()
    if path is None:
        _state = _State(built_in)
    else:
        try:
            _state = _State(read(path), path=str(path))
            log.info(_("Ranking rules: %s"), path)
        except RulesError as exc:
            _state = _State(built_in, path=str(path), error=str(exc))
            log.error(_("%s is not used: %s. The built-in ranking rules stay in place."), path, exc)
    return _state.rules


def _loaded() -> _State:
    if _state is None:
        load()
    assert _state is not None
    return _state


def current() -> Rules:
    return _loaded().rules


def error() -> str:
    return _loaded().error


def is_custom() -> bool:
    state = _loaded()
    return bool(state.path) and not state.error


def file_name() -> str:
    """Name of the custom file without its folder, which is nobody else's business."""
    return Path(_loaded().path).name if _loaded().path else ""


def default_focus() -> str:
    return _("fixed income, FX and monetary policy")


def focus() -> str:
    """What the rules favor, for sentences such as "weighted for ..."."""
    return current().description or default_focus()
