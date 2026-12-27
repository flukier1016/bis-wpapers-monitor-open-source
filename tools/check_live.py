#!/usr/bin/env python
"""Check that the parser still understands the live BIS website.

    python tools/check_live.py                      # newest listing page and its first paper (2 requests)
    python tools/check_live.py --html saved.html    # offline: a saved listing or paper page
    python tools/check_live.py --save tests/fixtures  # also write trimmed snapshots for the tests

Prints every field it found and exits with 1 when a required one is missing, so a
layout change shows up here before it shows up as an empty digest.

Snapshots keep the real markup but cut paragraphs short: the tests need the
structure, not a copy of BIS text.
"""
from __future__ import annotations

import argparse
import math
import re
import sys
import time
from datetime import date
from pathlib import Path

import httpx
from bs4 import BeautifulSoup, NavigableString

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import bis, config  # noqa: E402

PARAGRAPH_LIMIT = 160
SECTIONS = ("focus", "contribution", "findings", "abstract")
PAGE_SIZE = 10          # papers on one listing page


def _shorten(node, limit: int = PARAGRAPH_LIMIT) -> None:
    """Cut the text of one element to about `limit` characters, keeping its tags."""
    left = limit
    for text in list(node.find_all(string=True)):
        value = str(text)
        if left <= 0:
            text.replace_with("")
        elif len(value) > left:
            text.replace_with(NavigableString(value[:left].rstrip() + " [...]"))
            left = 0
        else:
            left -= len(value.strip())


def is_listing(soup: BeautifulSoup) -> bool:
    """Paper pages can have cards too (data sets, appendices), but only a listing counts them."""
    return bool(soup.find(string=bis._LISTING_TOTAL_RE))


def trim(html: str) -> str:
    """Reduce a BIS page to the parts the parser reads."""
    soup = BeautifulSoup(html, "html.parser")
    keep: list[str] = []
    for meta in soup.select('meta[name="abstract"], meta[name^="citation_"]'):
        if meta.get("name") == "abstract" and len(meta["content"]) > PARAGRAPH_LIMIT:
            meta["content"] = meta["content"][:PARAGRAPH_LIMIT].rstrip() + " [...]"
        keep.append(str(meta))
    head = "\n".join(keep)
    body: list[str] = []
    if is_listing(soup):
        total = soup.find(string=bis._LISTING_TOTAL_RE)
        if total:
            body.append(str(total.parent))
        for card in soup.select(".card-wrapper"):
            for description in card.select(".card-description"):
                _shorten(description)
            body.append(str(card))
        body += [str(p) for p in soup.select("ul.pagination, ul.pager")[:1]]
    else:
        body += [str(n) for n in soup.select("h1")[:1]]
        body += [str(n) for n in soup.select('a[href$=".pdf"]')]
        body += [str(n) for n in soup.select(".publication-sidebar")[:1]]
        for node in soup.select(".text__component"):
            for paragraph in node.find_all(["p", "li"]):
                _shorten(paragraph)
            body.append(str(node))
    text = "\n".join(re.sub(r"[ \t]+\n|\n[ \t]*(?=\n)", "\n", part) for part in body)
    text = re.sub(r"\n{2,}", "\n", re.sub(r"[ \t]{2,}", " ", text))
    return f"<!doctype html>\n<html><head>\n{head}\n</head><body>\n{text}\n</body></html>\n"


def report_listing(html: str) -> tuple[bool, list[bis.PaperStub]]:
    unreadable: list[str] = []
    stubs, total, last_page, appendices = bis.parse_publications_page(html, unreadable)
    print(f"listing: {total} items, last page index {last_page}, "
          f"{len(stubs)} papers and {appendices} appendices on this page")
    ok = bool(stubs) and not unreadable
    for problem in unreadable:
        print(f"  UNREADABLE: {problem}")
    # A renamed class would silently drop entries or pages; the numbers must agree.
    # The page also shows a few cards that are not search results.
    cards = sum("BIS Working Paper" in card.get_text(" ")
                for card in BeautifulSoup(html, "html.parser").select(".card-wrapper"))
    if len(stubs) + appendices + len(unreadable) != cards:
        ok = False
        print(f"  UNREAD ENTRIES: {cards} cards on the page")
    # The last page itself has no link to the last page; it is the one with fewer entries
    if last_page != max(math.ceil(total / PAGE_SIZE) - 1, 0) and not (last_page == 0 and cards < PAGE_SIZE):
        ok = False
        print(f"  WRONG LAST PAGE: {total} items need {math.ceil(total / PAGE_SIZE)} pages")
    for stub in stubs:
        missing = [n for n in ("title", "authors", "pub_date", "source_url") if not getattr(stub, n)]
        ok = ok and not missing
        print(f"  No {stub.series}  {stub.pub_date or '????-??-??'}  {stub.title[:70]}"
              + (f"  MISSING {', '.join(missing)}" if missing else ""))
    return ok, stubs


def report_paper(html: str, expected: str = "") -> bool:
    detail = bis.parse_publication_detail(html)
    ok = True
    for name in SECTIONS:
        size = len(getattr(detail, name))
        ok = ok and size > 0
        print(f"  {name:<13}{'ok' if size else 'MISSING'} ({size} characters)")
    for name in ("series", "jel_codes", "pdf_url", "pdf_pages"):
        value = getattr(detail, name)
        ok = ok and bool(value)
        print(f"  {name:<13}{value or 'MISSING'}")
    # BIS stopped publishing keywords for new papers after its August 2026 redesign
    print(f"  {'keywords':<13}{detail.keywords or 'none (optional)'}")
    if expected and detail.series != expected:
        print(f"  WRONG PAPER: the page names No {detail.series or '?'}, expected {expected}")
        ok = False
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--html", type=Path, help="check a saved page instead of the live site")
    parser.add_argument("--url", help="check this paper page instead of the newest one")
    parser.add_argument("--save", type=Path, metavar="DIR", help="write trimmed snapshots to DIR")
    args = parser.parse_args()

    def save(name: str, html: str) -> None:
        if args.save:
            target = args.save / name
            target.write_text(trim(html), encoding="utf-8")
            print(f"saved {target}")

    if args.html:
        html = args.html.read_text(encoding="utf-8")
        ok = report_listing(html)[0] if is_listing(BeautifulSoup(html, "html.parser")) else report_paper(html)
        save(f"{args.html.stem}.html", html)
        return 0 if ok else 1

    today = date.today().isoformat()
    ok, expected, url = True, "", args.url
    with httpx.Client(timeout=config.HTTP_TIMEOUT, follow_redirects=True,
                      headers={"User-Agent": config.USER_AGENT}) as client:
        if not url:
            page = client.get(config.BIS_LISTING_URL)
            page.raise_for_status()
            ok, stubs = report_listing(page.text)
            save(f"listing_{today}.html", page.text)
            if not stubs:
                return 1
            expected, url = stubs[0].series, stubs[0].source_url
            time.sleep(max(config.FETCH_DELAY_MS / 1000, 1))
        page = client.get(url)
        page.raise_for_status()
    print(f"paper: {page.url}")
    ok = report_paper(page.text, expected) and ok
    save(f"paper_wp{expected or bis.parse_publication_detail(page.text).series or 'unknown'}.html", page.text)
    print("OK" if ok else "CHECK FAILED: BIS may have changed its pages")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
