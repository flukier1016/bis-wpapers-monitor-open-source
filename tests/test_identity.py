"""Which stored paper is which entry of the listing? One row for each piece of evidence, with invented papers."""
from __future__ import annotations

import pytest

from app import identity
from app.bis import PaperStub

LEE, KIM = "Anna Lee", "Bo Kim"
GONE, OTHER_TITLE = "dropped", "retitled"


@pytest.mark.parametrize("stored, listed, expected", [
    # The address of the page changed, nothing else
    ({7: ("Credit cycles", LEE, "old")}, {7: ("Credit cycles", LEE, "new")}, {}),
    # Another number. The authors of one of the two may be unknown
    ({7: ("Credit cycles", LEE, "a")}, {8: ("Credit cycles", LEE, "b")}, {7: 8}),
    ({7: ("Credit cycles", "", "a")}, {8: ("Credit cycles", LEE, "b")}, {7: 8}),
    ({7: ("Credit cycles", LEE, "a")}, {8: ("Credit cycles", "", "b")}, {7: 8}),
    # Names with initials or without accents are the same people, two people called Lee are not
    ({7: ("Credit cycles", "P Hördahl", "a")}, {8: ("Credit cycles", "Peter Hordahl", "b")}, {7: 8}),
    ({7: ("Credit cycles", LEE, "a")}, {8: ("Credit cycles", "Bo Lee", "b")}, {}),
    # Number, a slip in the title and the authors were all corrected, but the address stayed
    ({7: ("Credit cycels", KIM, "a")}, {8: ("Credit cycles", LEE, "a")}, {7: 8}),
    # The same address with quite another title: a new title if the authors are the same, otherwise another paper
    ({7: ("Working title", LEE, "a")}, {7: ("Credit cycles and banks", LEE, "a")}, {7: OTHER_TITLE}),
    ({7: ("Credit cycles", LEE, "a")}, {7: ("Inflation in small economies", KIM, "a")}, {7: GONE}),
    # All parts of a series move up by one, and the title of the first is changed a little
    ({10: ("Money and credit I", LEE, "a"), 11: ("Money and credit II", LEE, "b")},
     {11: ("Money and credit, part I", LEE, "c"), 12: ("Money and credit II", LEE, "d")}, {10: 11, 11: 12}),
    # The number of a paper that vanished goes to one whose title was corrected in the same week
    ({10: ("Tariffs and trade diverzion", LEE, "a"), 11: ("Savings in small economies", KIM, "b")},
     {11: ("Tariffs and trade diversion", LEE, "c")}, {10: 11, 11: GONE}),
    # Two entries had the same title by mistake: the one that is right keeps its number
    ({10: ("Credit cycles", LEE, "a"), 11: ("Credit cycles", LEE, "b")},
     {10: ("Credit cycles", LEE, "a"), 11: ("Bank runs and panics", LEE, "c")}, {11: OTHER_TITLE}),
])
def test_each_paper_is_recognized(stored, listed, expected) -> None:
    known = {f"/publ/work{n}": identity.Known(title, [authors] if authors else [], f"https://www.bis.org/publications/{page}")
             for n, (title, authors, page) in stored.items()}
    entries = {f"/publ/work{n}": PaperStub(f"/publ/work{n}", str(n), title, [authors] if authors else [], source_url=f"https://www.bis.org/publications/{page}")
               for n, (title, authors, page) in listed.items()}
    found = identity.match(known, entries)
    seen = {int(old[10:]): int(stub.series) for old, stub in found.moves.items()}
    seen |= {int(path[10:]): GONE for path in found.dropped} | {int(path[10:]): OTHER_TITLE for path in found.retitled}
    assert seen == expected


def test_a_reused_number_does_not_keep_the_old_paper_when_the_authors_changed() -> None:
    # BIS puts the number and the title in the slug, so a reused number with the same title keeps the old address
    page = "https://www.bis.org/publications/working-paper-7-credit-cycles"
    known = {"/publ/work7": identity.Known("Credit cycles", ["Anna Lee"], page)}
    listed = {
        "/publ/work7": PaperStub("/publ/work7", "7", "Credit cycles", ["Bo Kim"], source_url=page),
        "/publ/work8": PaperStub("/publ/work8", "8", "Credit cycles", ["Anna Lee"],
                                source_url="https://www.bis.org/publications/working-paper-8-credit-cycles"),
    }
    found = identity.match(known, listed)
    assert found.moves == {"/publ/work7": listed["/publ/work8"]} and found.dropped == [] and found.retitled == []


def test_an_added_coauthor_on_the_same_number_keeps_the_paper() -> None:
    page = "https://www.bis.org/publications/working-paper-7-credit-cycles"
    known = {"/publ/work7": identity.Known("Credit cycles", ["Anna Lee"], page)}
    listed = {"/publ/work7": PaperStub("/publ/work7", "7", "Credit cycles", ["Anna Lee", "Bo Kim"], source_url=page)}
    assert identity.match(known, listed) == identity.Matches()


def test_a_full_author_change_on_the_same_number_is_another_paper() -> None:
    page = "https://www.bis.org/publications/working-paper-7-credit-cycles"
    known = {"/publ/work7": identity.Known("Credit cycles", ["Anna Lee"], page)}
    listed = {"/publ/work7": PaperStub("/publ/work7", "7", "Credit cycles.", ["Bo Kim"], source_url=page)}
    found = identity.match(known, listed)
    assert found.dropped == ["/publ/work7"] and found.moves == {} and found.retitled == []


def test_the_next_part_of_a_study_is_not_the_same_paper() -> None:
    known = {"/publ/work7": identity.Known("Credit cycles: part one", ["Anna Lee"],
                                          "https://www.bis.org/publications/working-paper-7-credit-cycles-part-one")}
    listed = {"/publ/work7": PaperStub("/publ/work7", "7", "Credit cycles, part two", ["Anna Lee"],
                                      source_url="https://www.bis.org/publications/working-paper-7-credit-cycles-part-two")}
    found = identity.match(known, listed)
    assert found.dropped == ["/publ/work7"] and found.retitled == []


def test_two_papers_that_swap_numbers_follow_their_authors() -> None:
    known = {
        "/publ/work7": identity.Known("Credit cycles", ["Anna Lee"], "https://www.bis.org/publications/working-paper-7-credit-cycles"),
        "/publ/work8": identity.Known("Credit cycles", ["Bo Kim"], "https://www.bis.org/publications/working-paper-8-credit-cycles"),
    }
    listed = {
        "/publ/work7": PaperStub("/publ/work7", "7", "Credit cycles", ["Bo Kim"],
                                source_url="https://www.bis.org/publications/working-paper-7-credit-cycles"),
        "/publ/work8": PaperStub("/publ/work8", "8", "Credit cycles", ["Anna Lee"],
                                source_url="https://www.bis.org/publications/working-paper-8-credit-cycles"),
    }
    found = identity.match(known, listed)
    assert {old: stub.path for old, stub in found.moves.items()} == {"/publ/work7": "/publ/work8", "/publ/work8": "/publ/work7"}


def test_a_working_title_follows_the_author_when_the_number_and_page_change() -> None:
    known = {"/publ/work1324": identity.Known("Working title", ["A. Lee"],
                                             "https://www.bis.org/publications/working-paper-1324-working-title", "2026-07-16")}
    moved = PaperStub("/publ/work1325", "1325", "Credit cycles and banks", ["A. Lee"], "2026-07-16",
                      "https://www.bis.org/publications/working-paper-1325-credit-cycles")
    assert identity.match(known, {moved.path: moved}).moves == {"/publ/work1324": moved}


def test_an_unknown_author_is_not_retitled_onto_a_different_paper() -> None:
    known = {"/publ/work7": identity.Known("Credit cycles", [], "https://www.bis.org/publications/old")}
    listed = {
        "/publ/work7": PaperStub("/publ/work7", "7", "Inflation in small economies", ["Bo Kim"], source_url="https://www.bis.org/publications/inf"),
        "/publ/work8": PaperStub("/publ/work8", "8", "Credit cycles", ["Anna Lee"], source_url="https://www.bis.org/publications/lee"),
        "/publ/work9": PaperStub("/publ/work9", "9", "Credit cycles", ["Bo Kim"], source_url="https://www.bis.org/publications/kim"),
    }
    found = identity.match(known, listed)
    assert found.moves == {} and found.retitled == [] and found.dropped == []


def test_unread_authors_do_not_retitle_an_old_site_page_when_the_title_is_shared() -> None:
    known = {"/publ/work7": identity.Known("Credit cycles", [], "https://www.bis.org/publ/work7.htm")}
    listed = {
        "/publ/work7": PaperStub("/publ/work7", "7", "Inflation in small economies", ["Bo Kim"]),
        "/publ/work8": PaperStub("/publ/work8", "8", "Credit cycles", ["Anna Lee"]),
        "/publ/work9": PaperStub("/publ/work9", "9", "Credit cycles", ["Bo Kim"]),
    }
    found = identity.match(known, listed)
    assert found.moves == {} and found.retitled == [] and found.dropped == []


def test_unread_authors_do_not_keep_a_reused_number_when_the_title_is_shared() -> None:
    page = "https://www.bis.org/publications/working-paper-7-credit-cycles"
    for old_page, source7, source8 in (
        (page, page, "https://www.bis.org/publications/working-paper-8-credit-cycles"),
        ("https://www.bis.org/publ/work7.htm", "", ""),
    ):
        known = {"/publ/work7": identity.Known("Credit cycles", [], old_page)}
        listed = {
            "/publ/work7": PaperStub("/publ/work7", "7", "Credit cycles", ["Bo Kim"], source_url=source7),
            "/publ/work8": PaperStub("/publ/work8", "8", "Credit cycles", ["Anna Lee"], source_url=source8),
        }
        found = identity.match(known, listed)
        assert found.moves == {} and found.retitled == [] and found.dropped == []


def test_a_settled_paper_still_makes_its_title_ambiguous() -> None:
    known = {
        "/publ/work6": identity.Known("Credit cycles", [], "https://www.bis.org/publications/six"),
        "/publ/work7": identity.Known("Credit cycles", ["Anna Lee"], "https://www.bis.org/publications/seven"),
    }
    listed = {
        "/publ/work7": PaperStub("/publ/work7", "7", "Credit cycles", ["Anna Lee"], source_url="https://www.bis.org/publications/seven"),
        "/publ/work8": PaperStub("/publ/work8", "8", "Credit cycles", ["Bo Kim"], source_url="https://www.bis.org/publications/eight"),
    }
    assert identity.match(known, listed) == identity.Matches()


def test_a_shared_title_is_not_enough_when_the_authors_are_unknown() -> None:
    """Two listing entries with the same title, and a stored paper whose authors were never read."""
    known = {"/publ/work7": identity.Known("Credit cycles", [], "https://www.bis.org/publications/old")}
    listed = {
        "/publ/work8": PaperStub("/publ/work8", "8", "Credit cycles", ["Anna Lee"], source_url="https://www.bis.org/publications/a"),
        "/publ/work9": PaperStub("/publ/work9", "9", "Credit cycles", ["Bo Kim"], source_url="https://www.bis.org/publications/b"),
    }
    assert identity.match(known, listed) == identity.Matches()
