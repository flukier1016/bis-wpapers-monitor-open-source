"""Which stored paper is which entry of the listing?

A paper is stored under its number, but BIS corrects numbers and titles after publication:
a paper listed as No 1324 becomes No 1325, and another one gets No 1324. Going by the number
alone would mail the first paper twice, never mail the second, and show the title of one with
the abstract of the other.

The evidence, strongest first:
1. the same number, with compatible authors and either a title that is the same paper or the same page address;
2. another number, with the same page address, or with the same title and an author in common.
   The title alone is not enough: a new paper can carry the title of another by mistake;
3. the same number, with a title that is only a slip of the old one;
4. another number that is new or has changed hands, with almost the same title and an author in common;
5. the old number and title are both gone, and exactly one new listing has the same author and publication date.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Mapping, NamedTuple, Sequence

from .bis import PaperStub
from .search import fold

# Among the 1405 papers of December 2026, the most similar titles of two papers that share
# an author reach 0.70
_ALIKE = 0.75


class Known(NamedTuple):
    title: str
    authors: Sequence[str]
    page: str
    pub_date: str = ""


@dataclass
class Matches:
    moves: dict[str, PaperStub] = field(default_factory=dict)   # key of a stored paper -> its entry under another number
    dropped: list[str] = field(default_factory=list)            # the number now belongs to another paper, and this one is not listed
    retitled: list[str] = field(default_factory=list)           # the same number and authors, but quite another title


def _people(names: Sequence[str]) -> set[str]:
    """Surname and first initial, without accents: “P Hördahl” is “Peter Hördahl”."""
    found = set()
    for name in names:
        if words := fold(name).replace(".", " ").split():
            found.add(f"{words[0][0]} {words[-1]}")
    return found


def alike(one: str, other: str) -> bool:
    return one == other or SequenceMatcher(None, one.casefold(), other.casefold(), autojunk=False).ratio() >= _ALIKE


_TOKEN = re.compile(r"[a-z0-9]+")
_SHORT = 3


def _tokens(title: str) -> list[str]:
    return _TOKEN.findall(title.casefold())


def _token_slip(one: str, other: str) -> bool:
    """A typo inside one word. Short words, numbers and part labels have to match exactly."""
    if one == other:
        return True
    if min(len(one), len(other)) <= _SHORT or one.isdigit() or other.isdigit():
        return False
    return SequenceMatcher(None, one, other, autojunk=False).ratio() >= 0.8


def same_paper_title(one: str, other: str) -> bool:
    """True when the titles differ only by punctuation or a slip, not by a changed part or word."""
    if one.casefold() == other.casefold() or _tokens(one) == _tokens(other):
        return True
    if not alike(one, other):
        return False
    left, right = _tokens(one), _tokens(other)
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, left, right, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        if tag == "replace" and i2 - i1 == j2 - j1 and all(
                _token_slip(left[i], right[j]) for i, j in zip(range(i1, i2), range(j1, j2))):
            continue
        return False
    return True


_PART = {"one", "two", "three", "four", "five", "i", "ii", "iii", "iv", "v", "1", "2", "3", "4", "5"}


def keeps_title(one: str, other: str) -> bool:
    """Same number: a slip or a longer form of the same title, but not the next part of a study."""
    if same_paper_title(one, other):
        return True
    if not alike(one, other):
        return False
    left, right = set(_tokens(one)), set(_tokens(other))
    return not ((left ^ right) & _PART)


def _share_an_author(old: Known, stub: PaperStub) -> bool:
    """Also true if the authors of one of them are unknown."""
    return not old.authors or not stub.authors or bool(_people(old.authors) & _people(stub.authors))


def _related(old: Known, stub: PaperStub) -> bool:
    return _share_an_author(old, stub) or alike(old.title, stub.title)


def _authors_fit(old: Known, stub: PaperStub) -> bool:
    """Known authors have to overlap. An unread name does not contradict the listing."""
    return _share_an_author(old, stub)


def _same_page(old: Known, stub: PaperStub) -> bool:
    if old.page and old.page == stub.abstract_url:
        return True
    # The old site used /publ/workN.htm; the new site uses a publications slug for the same number.
    return bool(re.search(rf"/publ/work{re.escape(stub.series)}\.htm$", old.page or "")) and "/publications/" in (stub.abstract_url or "")


def same_title(old: Known, stub: PaperStub) -> bool:
    return old.title.casefold() == stub.title.casefold()


def _claimed_elsewhere(old: Known, path: str, listed: Mapping[str, PaperStub]) -> bool:
    """Another listing entry has this title and at least one of the stored authors.

    Unread authors cannot rule a twin out, so another copy of the title is enough.
    """
    twins = [stub for stub in listed.values() if stub.path != path and same_title(old, stub)]
    if not twins:
        return False
    if not old.authors:
        return True
    mine = _people(old.authors)
    return any(mine & _people(stub.authors) for stub in twins)


def match(stored: Mapping[str, Known], listed: Mapping[str, PaperStub]) -> Matches:
    """stored: papers by path, and under any other key those that have no number at the moment."""
    result = Matches()
    # Same number is the same paper only while the authors still fit. The page address of a
    # reused number often stays the same, because BIS puts the number and the title in the slug.
    settled = {path for path in stored.keys() & listed.keys()
               if _authors_fit(stored[path], listed[path])
               and (keeps_title(stored[path].title, listed[path].title)
                    or _same_page(stored[path], listed[path]) and _related(stored[path], listed[path]))
               and not _claimed_elsewhere(stored[path], path, listed)}
    free = {path: stub for path, stub in listed.items() if path not in settled}
    by_page = {stub.abstract_url: stub.path for stub in free.values()}
    titles: dict[str, list[str]] = {}
    for stub in listed.values():
        titles.setdefault(stub.title.casefold(), []).append(stub.path)
    # A title that appears twice in the listing cannot identify a paper by itself
    by_title = {stub.title.casefold(): stub.path for stub in free.values()
                if len(titles[stub.title.casefold()]) == 1}
    rest: list[str] = []
    for path, old in stored.items():
        if path in settled:
            if not alike(old.title, listed[path].title):
                result.retitled.append(path)
            continue
        page, title = free.get(by_page.get(old.page, "")), free.get(by_title.get(old.title.casefold(), ""))
        if page and page.path != path and _related(old, page):
            result.moves[path] = free.pop(page.path)
        elif title and _share_an_author(old, title):
            result.moves[path] = free.pop(title.path)
        else:
            rest.append(path)

    for path in rest:
        old, entry = stored[path], free.get(path)       # no entry if another paper has just taken it
        if entry and _authors_fit(old, entry) and not _claimed_elsewhere(old, path, listed) and (
                keeps_title(old.title, entry.title) or _same_page(old, entry)):
            continue
        candidates = [stub for stub in free.values()
                      if _share_an_author(old, stub) and alike(old.title, stub.title)
                      and (old.authors or len(titles.get(stub.title.casefold(), [])) == 1 or _same_page(old, stub))
                      and stub.path != path
                      and (stub.path not in stored or stub.path in result.moves
                           or not _authors_fit(stored[stub.path], listed.get(stub.path, stub))
                           or not keeps_title(stored[stub.path].title, listed.get(stub.path, stub).title))]
        new = candidates[0] if len(candidates) == 1 else None
        if new:
            result.moves[path] = free.pop(new.path)
        elif entry and _share_an_author(old, entry) and not alike(old.title, entry.title) and (
                old.authors and entry.authors
                or not any(stub.path != path and alike(old.title, stub.title) for stub in listed.values())):
            result.retitled.append(path)
        elif path in listed:
            # The old title is still on more than one listing: leave the stored paper until they can be told apart.
            if sum(same_title(old, stub) for stub in listed.values()) > 1:
                continue
            result.dropped.append(path)
        elif old.authors and old.pub_date and not any(same_title(old, stub) for stub in listed.values()):
            dated = [stub for stub in free.values()
                     if stub.pub_date == old.pub_date and stub.authors and _people(old.authors) & _people(stub.authors)
                     and stub.path not in stored]
            if len(dated) == 1:
                result.moves[path] = free.pop(dated[0].path)
    return result
