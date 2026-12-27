"""Ranking: which papers to read first, and why.

No language model is involved. The rules come from ranking.toml (see ranking.py):

  1. JEL codes, which the authors assign
  2. topics in the title, the keywords and the text
  3. which parts of the BIS summary exist
  4. the length of the PDF

A score is always the sum of its parts. The parts are stored with the paper and listed
on its page, so every rank can be traced back to a line in the rules.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, NamedTuple

from . import ranking
from .bis import PaperDetail
from .i18n import _, _n


class Part(NamedTuple):
    """One line of a score. Stored as a JSON list, so new fields go at the end."""

    kind: str               # jel | jel_limit | topic | structure | length | floor
    name: str               # the JEL code of the paper, the topic, the part of the summary or the page count
    points: int
    place: str = ""         # topics: title | keywords | text; JEL: the listed prefix, unless it is the code itself


@dataclass(frozen=True)
class Score:
    total: int
    why: str
    parts: tuple[Part, ...] = ()


def scored(paper: dict[str, Any]) -> bool:
    """Papers of which only the title is known have no score. The 0 in the database is no verdict."""
    return bool(paper.get("detail_fetched") or paper.get("relevance_why"))


# ---------------------------------------------------------------- parts
def _jel_parts(rules: ranking.Rules, codes: list[str]) -> list[Part]:
    """The best code of each group (E43 and E44 are both E4), for a limited number of groups.

    Without the limits, a paper would rank high for listing many codes.
    """
    best: dict[str, tuple[int, str, str]] = {}
    for text in codes:
        found = re.match(r"\s*([A-Za-z]\d{0,2})(?![A-Za-z\d])", text)      # "F34 - International Lending"
        if not found:
            continue
        code = found.group(1).upper()
        prefix, weight = rules.jel_weight(code)
        if weight and (code[:2] not in best or weight > best[code[:2]][0]):
            best[code[:2]] = (weight, code, "" if prefix == code else prefix)

    ordered = [Part("jel", code, weight, prefix) for weight, code, prefix in sorted(best.values(), key=lambda b: (-b[0], b[1]))]
    parts = [part for part in ordered if part.points > 0][: rules.jel_max_groups]
    over = sum(part.points for part in parts) - rules.jel_max_points
    if over > 0:
        parts.append(Part("jel_limit", "", -over))
    return parts + [part for part in ordered if part.points < 0]


def _topic_parts(rules: ranking.Rules, title: str, detail: PaperDetail) -> list[Part]:
    """Each topic counts once, in the place where it is worth the most."""
    places = sorted(
        (
            (rules.in_title, "title", title),
            # Keywords are separate phrases; joining them with a space would create new ones
            (rules.in_keywords, "keywords", " | ".join(detail.keywords)),
            (rules.in_text, "text", f"{detail.focus} | {detail.abstract}"),
        ),
        key=lambda place: -place[0],
    )
    texts = [(factor, place, rules.without_ignored(text)) for factor, place, text in places]
    parts = []
    for term, weight, pattern in rules.terms():
        for factor, place, text in texts:
            if pattern.search(text):
                if points := int(weight * factor):
                    parts.append(Part("topic", term, points, place))
                break
    return sorted(parts, key=lambda part: -part.points)


def _length_parts(rules: ranking.Rules, pages: int) -> list[Part]:
    points = 0
    if pages > rules.long_pages:
        points = rules.long_points
    elif 0 < pages <= rules.short_pages:
        points = rules.short_points
    return [Part("length", str(pages), points)] if points else []


# ---------------------------------------------------------------- score
def score_paper(
    title: str, detail: PaperDetail, *, provisional: bool = False, rules: ranking.Rules | None = None
) -> Score:
    """provisional: the paper page has not been read yet, so only the title and the
    listing excerpt are known and the parts of the summary are not judged."""
    rules = rules or ranking.current()
    parts = _jel_parts(rules, detail.jel_codes) + _topic_parts(rules, title, detail)
    if not provisional:
        parts += [
            Part("structure", name, points)
            for name, points in rules.structure.items()
            if points and getattr(detail, name)
        ]
    parts += _length_parts(rules, detail.pdf_pages or 0)
    total = sum(part.points for part in parts)
    if total < 0:
        parts.append(Part("floor", "", -total))
        total = 0
    complete = not provisional and all((detail.focus, detail.contribution, detail.findings, detail.abstract))
    return Score(total, _why(rules, parts, provisional=provisional, complete=complete), tuple(parts))


def score_stored(paper: dict[str, Any], rules: ranking.Rules | None = None) -> Score:
    """Score a paper from the database (a dictionary from db.row_to_dict)."""
    detail = PaperDetail(
        focus=paper["focus"], contribution=paper["contribution"], findings=paper["findings"], abstract=paper["abstract"],
        jel_codes=paper["jel_codes"], keywords=paper["keywords"], pdf_pages=paper["pdf_pages"],
    )
    # Not detail_fetched alone: a paper that an older parser stored in part waits to be
    # fetched again, but its page already shows that part, so it counts
    provisional = not paper["detail_fetched"] and not detail.has_summary
    if provisional:
        detail.abstract = paper["teaser"]
    return score_paper(paper["title"], detail, provisional=provisional, rules=rules)


def _why(rules: ranking.Rules, parts: list[Part], *, provisional: bool, complete: bool) -> str:
    """One line for tables and mails. The paper page lists the parts themselves."""
    codes = sorted(part.name for part in parts if part.kind == "jel" and part.points > 0)
    topics = [ranking.plain_term(part.name) for part in parts if part.kind == "topic" and part.points > 0]
    lowered = [ranking.plain_term(part.name) for part in parts if part.kind in ("jel", "topic") and part.points < 0]
    reasons: list[str] = []
    if provisional:
        reasons.append(_("Provisional (abstract not available yet)"))
    if codes:
        reasons.append(_("JEL matches: {codes}").format(codes="/".join(codes)))
    if topics:
        reasons.append(_("Topics: {words}").format(words=_(", ").join(topics[:4])))
    if not codes and not topics:
        reasons.append(_("Little overlap with {focus}").format(focus=rules.description or ranking.default_focus()))
    if lowered:
        reasons.append(_("Lowered by: {words}").format(words=_(", ").join(lowered[:4])))
    if complete:
        reasons.append(_("Complete four-part abstract"))
    for part in parts:
        if part.kind == "length" and int(part.name) > rules.long_pages:
            reasons.append(_n("Long ({count} page)", "Long ({count} pages)", int(part.name)))
        elif part.kind == "length":
            reasons.append(_n("Concise ({count} page)", "Concise ({count} pages)", int(part.name)))
    return _("; ").join(reasons)


def describe(part: Part) -> str:
    """One part of a score in words, for the paper page."""
    if part.kind == "jel" and part.place:
        return _("JEL code {code} (listed as {prefix})").format(code=part.name, prefix=part.place)
    if part.kind == "jel":
        return _("JEL code {code}").format(code=part.name)
    if part.kind == "jel_limit":
        return _("Limit for JEL codes together")
    if part.kind == "topic":
        text = {
            "title": _("“{topic}” in the title"),
            "keywords": _("“{topic}” in the keywords"),
        }.get(part.place, _("“{topic}” in the text"))
        return text.format(topic=ranking.plain_term(part.name))
    if part.kind == "structure":
        return {
            "findings": _("Has a Findings section"),
            "contribution": _("Has a Contribution section"),
        }.get(part.name, _("Has an abstract"))
    if part.kind == "length":
        return _n("{count} page", "{count} pages", int(part.name))
    return _("Scores stop at 0")


# ---------------------------------------------------------------- labels
def tier(score: int, rules: ranking.Rules | None = None) -> str:
    """The label for a score: high, medium or low. tier_label gives the text to show."""
    rules = rules or ranking.current()
    if score >= rules.high:
        return "high"
    if score >= rules.medium:
        return "medium"
    return "low"


def tier_label(code: str) -> str:
    return {"high": _("High"), "medium": _("Medium"), "low": _("Low")}[code]
