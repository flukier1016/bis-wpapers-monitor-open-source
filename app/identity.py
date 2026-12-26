"""Which stored paper is which entry of the listing?

A paper is stored under its number, but BIS corrects numbers and titles after publication:
a paper listed as No 1324 becomes No 1325, and another one gets No 1324. Going by the number
alone would mail the first paper twice, never mail the second, and show the title of one with
the abstract of the other.

The evidence, strongest first:
1. the same number, with the same title and compatible authors, or the same page address;
2. another number, with the same page address, or with the same title and an author in common.
   The title alone is not enough: a new paper can carry the title of another by mistake;
3. the same number, with almost the same title;
4. another number that is new or has changed hands, with almost the same title and an author in common;
5. the same number, with an author in common.
"""
from __future__ import annotations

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


def _share_an_author(old: Known, stub: PaperStub) -> bool:
    """Also true if the authors of one of them are unknown."""
    return not old.authors or not stub.authors or bool(_people(old.authors) & _people(stub.authors))


def _related(old: Known, stub: PaperStub) -> bool:
    return _share_an_author(old, stub) or alike(old.title, stub.title)


def same_title(old: Known, stub: PaperStub) -> bool:
    return old.title.casefold() == stub.title.casefold()


def _claimed_elsewhere(old: Known, path: str, listed: Mapping[str, PaperStub]) -> bool:
    """Another listing entry has this title and at least one of the stored authors."""
    if not old.authors:
        return False
    mine = _people(old.authors)
    return any(stub.path != path and same_title(old, stub) and bool(mine & _people(stub.authors))
               for stub in listed.values())


def match(stored: Mapping[str, Known], listed: Mapping[str, PaperStub]) -> Matches:
    """stored: papers by path, and under any other key those that have no number at the moment."""
    result = Matches()
    # Same number is the same paper only while the authors still fit. The page address of a
    # reused number often stays the same, because BIS puts the number and the title in the slug.
    settled = {path for path in stored.keys() & listed.keys()
               if (same_title(stored[path], listed[path]) and _share_an_author(stored[path], listed[path])
                   or stored[path].page == listed[path].abstract_url and _related(stored[path], listed[path]))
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
        if entry and alike(old.title, entry.title) and (
                _share_an_author(old, entry)
                or old.page == entry.abstract_url and not _claimed_elsewhere(old, path, listed)):
            continue
        candidates = [stub for stub in free.values()
                      if _share_an_author(old, stub) and alike(old.title, stub.title)
                      and (old.authors or len(titles.get(stub.title.casefold(), [])) == 1 or stub.abstract_url == old.page)
                      and (stub.path not in stored or stub.path in result.moves or not alike(stored[stub.path].title, stub.title))]
        new = candidates[0] if len(candidates) == 1 else None
        if new:
            result.moves[path] = free.pop(new.path)
        elif entry and _share_an_author(old, entry) and (
                old.authors and entry.authors
                or not any(stub.path != path and alike(old.title, stub.title) for stub in listed.values())):
            result.retitled.append(path)
        elif path in listed:
            result.dropped.append(path)
    return result
