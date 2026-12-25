"""An Atom feed of the newest papers, for any RSS reader (RFC 4287)."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from typing import Any, Sequence

from . import config, i18n, render, scoring
from .i18n import _

CONTENT_TYPE = "application/atom+xml"

# Readers recognize a paper by this id, so it has to stay the same even when BIS moves its pages
_ID = "https://www.bis.org{path}.htm"
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_NOT_XML = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _add(parent: ET.Element, tag: str, text: str = "", **attributes: str) -> ET.Element:
    element = ET.SubElement(parent, tag, {name: _NOT_XML.sub("", value) for name, value in attributes.items()})
    element.text = _NOT_XML.sub("", text)
    return element


def _published(paper: dict[str, Any]) -> str:
    """BIS gives a day without a time."""
    date = paper.get("pub_date") or ""
    return f"{date}T00:00:00Z" if _DATE.fullmatch(date) else ""


def _updated(paper: dict[str, Any]) -> str:
    """When the paper turned up here, or its abstract if that came later.

    Papers from before the first check keep their publication date. Otherwise a new
    subscriber would see all of them as news of the day the monitor was installed. That
    check also fetches the newest abstracts, which takes some minutes, also past midnight.
    """
    seen, abstract = (str(paper.get(name) or "")[:19] for name in ("first_seen_at", "detail_at"))
    if paper.get("is_baseline") and (not abstract or datetime.fromisoformat(abstract) - datetime.fromisoformat(seen) < timedelta(hours=12)):
        return _published(paper) or f"{seen}Z"
    return f"{max(seen, abstract)}Z"


def _entry(feed: ET.Element, paper: dict[str, Any], base: str) -> None:
    entry = _add(feed, "entry")
    _add(entry, "id", _ID.format(path=paper["path"]))
    _add(entry, "title", paper["title"])
    _add(entry, "updated", _updated(paper))
    if published := _published(paper):
        _add(entry, "published", published)
    for name in paper.get("authors") or []:
        _add(_add(entry, "author"), "name", name)
    here = f"{base}/paper/{paper['series']}"
    _add(entry, "link", rel="alternate", type="text/html", href=paper.get("abstract_url") or here)
    _add(entry, "link", rel="related", type="text/html", href=here, title=config.SITE_TITLE)
    if paper.get("pdf_url"):
        _add(entry, "link", rel="enclosure", type="application/pdf", href=paper["pdf_url"])
    for term in [*(paper.get("jel_codes") or []), *(paper.get("topics") or [])]:
        _add(entry, "category", term=term)
    _add(entry, "content", render.paper_to_html(paper), type="html")


def build(papers: Sequence[dict[str, Any]], *, base: str, link: str, page: str, about: str = "") -> bytes:
    """base: address of this site. link and page: the paths of this feed and of the same list as a page."""
    feed = ET.Element("feed", {"xmlns": "http://www.w3.org/2005/Atom", "xml:lang": i18n.html_lang()})
    _add(feed, "id", base + link)
    _add(feed, "title", config.SITE_TITLE + (f" · {about}" if about else ""))
    _add(feed, "updated", max((_updated(paper) for paper in papers), default="1970-01-01T00:00:00Z"))
    _add(_add(feed, "author"), "name", config.SITE_TITLE)
    _add(feed, "link", rel="self", type=CONTENT_TYPE, href=base + link)
    _add(feed, "link", rel="alternate", type="text/html", href=base + page)
    _add(feed, "generator", "bis-wpapers-monitor")
    for paper in papers:
        _entry(feed, paper, base)
    return ET.tostring(feed, encoding="utf-8", xml_declaration=True)
