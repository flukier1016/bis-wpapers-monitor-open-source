"""解析层测试：跑在真实抓下来的 BIS 摘要页快照上。"""
from __future__ import annotations

import html
import json
import re
from pathlib import Path

import pytest

from app import bis

FIXTURES = Path(__file__).parent / "fixtures"
PAGES = sorted(FIXTURES.glob("p*.htm"))


@pytest.mark.parametrize("path", PAGES, ids=lambda p: p.stem)
def test_all_four_sections_parsed(path: Path, caplog) -> None:
    detail = bis.parse_abstract_page(path.read_text(encoding="utf-8", errors="replace"))
    assert detail.focus, f"{path.stem} 缺 Focus"
    assert detail.contribution, f"{path.stem} 缺 Contribution"
    assert detail.findings, f"{path.stem} 缺 Findings"
    assert detail.abstract, f"{path.stem} 缺 Abstract"
    assert detail.has_summary
    assert "Summary" in path.read_text(encoding="utf-8", errors="replace") and not caplog.records, "平常的页面不留警告"


@pytest.mark.parametrize("path", PAGES, ids=lambda p: p.stem)
def test_sections_are_clean_text(path: Path) -> None:
    detail = bis.parse_abstract_page(path.read_text(encoding="utf-8", errors="replace"))
    for field in (detail.focus, detail.contribution, detail.findings, detail.abstract):
        assert "<" not in field, "残留 HTML 标签"
        assert "&#" not in field and "&amp;" not in field, "残留 HTML 实体"
        assert "﻿" not in field, "残留 BOM"
        assert "  " not in field, "残留连续空白"
        assert len(field) > 50


@pytest.mark.parametrize("path", PAGES, ids=lambda p: p.stem)
def test_jel_and_keywords_lifted_out_of_abstract(path: Path) -> None:
    """JEL / Keywords 两行应被摘到独立字段，不应留在 Abstract 正文里。"""
    detail = bis.parse_abstract_page(path.read_text(encoding="utf-8", errors="replace"))
    assert detail.jel_codes, "未解析出 JEL"
    assert detail.keywords, "未解析出关键词"
    assert not detail.abstract.startswith("JEL")
    assert "Keywords:" not in detail.abstract
    assert "JEL Codes:" not in detail.abstract


def test_known_paper_exact_content() -> None:
    """对 work1369 做一次精确断言，锁住解析行为。"""
    page = (FIXTURES / "p1369.htm").read_text(encoding="utf-8", errors="replace")
    detail = bis.parse_abstract_page(page)
    assert detail.focus.startswith("Historically, banks' holdings of sovereign debt")
    assert "sovereign-bank-NBFI nexus" in detail.abstract
    assert detail.findings.startswith("We find that banks' direct sovereign exposures")
    assert "F34" in detail.jel_codes
    assert "nexus" in detail.keywords


def test_missing_content_degrades_gracefully() -> None:
    assert bis.parse_abstract_page("<html><body>nothing here</body></html>").focus == ""
    assert bis.parse_abstract_page("").has_summary is False


def test_malformed_react_props_is_skipped() -> None:
    """属性必须用双引号，否则正则根本不匹配，这个测试就成了假通过。"""
    broken = '<div data-react-props="{not json"></div>'
    assert bis.extract_react_content(broken) is None


def _wrap(content: str) -> str:
    """把一段 content 包成真实页面那样的 data-react-props 属性。"""
    payload = json.dumps({"document": {"content": content}})
    return f'<div data-react-props="{html.escape(payload, quote=True)}"></div>'


def test_heading_with_attributes_still_parses() -> None:
    """BIS 只要给 h4 加个 class，旧写法就会解析出 0 段 —— 必须容忍属性。"""
    page = _wrap(
        '<h4 class="hdr">Focus</h4><p>Focus body text here.</p>'
        '<h4 >Findings</h4><p>Findings body text here.</p>'
    )
    detail = bis.parse_abstract_page(page)
    assert detail.focus == "Focus body text here."
    assert detail.findings == "Findings body text here."


def test_h3_headings_also_parse() -> None:
    page = _wrap("<h3>Focus</h3><p>Body via h3.</p>")
    assert bis.parse_abstract_page(page).focus == "Body via h3."


def test_jel_and_keywords_joined_by_br() -> None:
    """两行挤在同一个 <p> 里用 <br> 分隔时，不能把关键词丢掉、也不能污染 JEL。"""
    page = _wrap(
        "<h4>Abstract</h4><p>The abstract body.</p>"
        "<p>JEL Codes: E52, F31<br>Keywords: carry, basis</p>"
    )
    detail = bis.parse_abstract_page(page)
    assert detail.jel_codes == ["E52", "F31"]
    assert detail.keywords == ["carry", "basis"]
    assert detail.abstract == "The abstract body."


def test_bare_jel_prefix_is_recognised() -> None:
    page = _wrap("<h4>Abstract</h4><p>Body.</p><p>JEL: G12, G15</p>")
    detail = bis.parse_abstract_page(page)
    assert detail.jel_codes == ["G12", "G15"]
    assert "JEL" not in detail.abstract


def test_content_without_headings_still_yields_abstract() -> None:
    """BIS 换成无小标题排版时，至少要把摘要和 JEL/关键词救回来，而不是整段丢弃。"""
    body = "This paper studies something important. " * 8
    page = _wrap(f"<p>{body}</p><p>JEL Codes: E43</p><p>Keywords: rates</p>")
    detail = bis.parse_abstract_page(page)
    assert body.strip() in detail.abstract
    assert detail.jel_codes == ["E43"]
    assert detail.keywords == ["rates"]
    assert detail.has_summary


def test_unknown_section_is_logged_not_silently_dropped(caplog) -> None:
    page = _wrap("<h4>Focus</h4><p>Body.</p><h4>Brand New Section</h4><p>x</p>")
    with caplog.at_level("WARNING"):
        bis.parse_abstract_page(page)
    assert any("brand new section" in r.message.lower() for r in caplog.records)


# ---------------------------------------------------------------- 列表解析
LIST_PAYLOAD = {
    "list": {
        "/publ/work1369": {
            "path": "/publ/work1369",
            "short_title": "The evolving nexus",
            "publication_start_date": "2026-07-16",
            "authors": [{"id": 1, "name": "Stefan Avdjiev"}, {"id": 2, "name": "Bryan Hardy"}],
            "recurse_category": ["Working Papers", "Publications"],
        },
        "/publ/work1368": {
            "path": "/publ/work1368",
            "short_title": "Geopolitical risk",
            "publication_start_date": "2026-07-10",
            "authors": [{"id": 3, "name": "Someone"}],
            "recurse_category": ["Working Papers"],
        },
        # 同日不同刊号，用来验证次级排序
        "/publ/work1367": {
            "path": "/publ/work1367",
            "short_title": "Same day older number",
            "publication_start_date": "2026-07-16",
            "authors": [],
            "recurse_category": ["Working Papers"],
        },
        # 非 working paper，应被过滤
        "/publ/othr99": {
            "path": "/publ/othr99",
            "short_title": "Not a working paper",
            "publication_start_date": "2026-07-17",
            "recurse_category": ["Other"],
        },
    }
}


def test_list_parsing_filters_and_sorts() -> None:
    stubs = bis.parse_list_payload(LIST_PAYLOAD)
    assert [s.series for s in stubs] == ["1369", "1367", "1368"]
    assert all(s.path.startswith("/publ/work") for s in stubs)
    top = stubs[0]
    assert top.title == "The evolving nexus"
    assert top.authors == ["Stefan Avdjiev", "Bryan Hardy"]
    assert top.pub_date == "2026-07-16"
    assert top.abstract_url == "https://www.bis.org/publ/work1369.htm"
    assert top.pdf_url == "https://www.bis.org/publ/work1369.pdf"


def test_list_parsing_handles_empty() -> None:
    assert bis.parse_list_payload({}) == []
    assert bis.parse_list_payload({"list": {}}) == []


def test_merge_doc_json() -> None:
    detail = bis.PaperDetail(jel_codes=["F34"])
    merged = bis.merge_doc_json(
        detail,
        {
            "authors": [{"name": "A. Author"}, {"name": ""}],
            "jel_codes": ["F34 - International Lending and Debt Problems"],
            "pdf_pages": 37,
            "pdf_file_size": 687,
        },
    )
    assert merged.authors == ["A. Author"]
    assert merged.jel_codes == ["F34 - International Lending and Debt Problems"]
    assert merged.pdf_pages == 37
    assert merged.pdf_size_kb == 687


# ---------------------------------------------------------------- 新站（2026-08 起）
# 旧的 JSON 列表接口 2026-08 下旬起 404。下面两个夹具裁自 2026-11-16 的真实页面。
LISTING_PAGE = FIXTURES / "listing_page0.html"
PAPER_PAGE = FIXTURES / "paper_wp1300.html"

CARD = """<div class="card-wrapper"><a class="card-link" href="{href}">
  <div class="card-header"><span class="badge">BIS Working Paper</span>{number}
  <span class="card-date">{date}</span></div>
  <h5 class="card-heading">{title}</h5>{authors}</a></div>"""


def _card(series: str | None = "42", title: str = "Example", date: str = "23 Oct 2026",
          href: str = "/publications/example", authors: str = "A. Researcher") -> str:
    return CARD.format(
        href=href,
        number=f'<span class="badge">No {series}</span>' if series else "",
        date=date,
        title=title,
        authors=f'<a class="card-author__link">{authors}</a>' if authors else "",
    )


def _listing(*cards: str, total: int | None = None, last_page: int = 0) -> str:
    total = len(cards) if total is None else total
    pager = (f'<ul class="pager"><li class="pager__item--last">'
             f'<a href="?page={last_page}">Last</a></li></ul>') if last_page else ""
    return f"<h6>Displaying 1 - {len(cards)} of {total}</h6>{''.join(cards)}{pager}"


def test_invisible_characters_do_not_reach_titles_and_names() -> None:
    card = _card(title="Decentralized Fi\x02nance\u200b  and\u00a0banks", authors='\ufeff</a><a class="card-author__link">N.\u200b New\x1b[31m')
    [paper], *_counts = bis.parse_publications_page(_listing(card))
    assert (paper.title, paper.authors) == ("Decentralized Finance and banks", ["N. New[31m"])
    assert bis.plain_line(None) == "", "标签上没有这个属性时，不能存成 None 这个词"


def test_live_listing_page_parses() -> None:
    stubs, total, last_page, supplements = bis.parse_publications_page(
        LISTING_PAGE.read_text(encoding="utf-8")
    )
    assert (total, last_page, supplements) == (1403, 140, 0)
    # 页面上 13 张卡片，只有 10 张是 Working Paper
    assert [s.series for s in stubs] == [
        "1396", "1395", "1394", "1393", "1392", "1391", "1390", "1389", "1388", "1384",
    ]
    top = stubs[0]
    assert top.path == "/publ/work1396"
    assert top.pub_date == "2026-11-13"
    assert top.authors == ["Giovanni Lombardo"]
    assert top.source_url == (
        "https://www.bis.org/publications/"
        "working-paper-1396-eppur-si-muove-convergence-within-and-between-countries"
    )
    assert top.abstract_url == top.source_url
    assert top.pdf_url == "", "新站的 PDF 地址推不出来，要从论文页上拿"
    # 网址里不带刊号的论文，刊号来自卡片上的「No 1391」徽章
    no_number_in_url = {s.series: s.source_url for s in stubs}["1391"]
    assert no_number_in_url.endswith(
        "/scenarios-future-banking-implications-profitability-liquidity-and-solvency"
    )


def test_live_paper_page_parses() -> None:
    detail = bis.parse_publication_detail(PAPER_PAGE.read_text(encoding="utf-8"))
    assert detail.focus.startswith("We investigate the macroeconomic costs")
    assert detail.contribution and detail.findings
    assert detail.abstract.startswith("We use firm-level data")
    assert "JEL" not in detail.abstract and "Keywords" not in detail.abstract
    assert detail.jel_codes == ["E44", "G32", "E2"]
    assert detail.keywords == ["entrepreneurship", "risk", "credit constraints", "misallocation"]
    assert detail.pdf_url == (
        "https://www.bis.org/publications/"
        "working-paper-1300-aggregate-costs-uninsurable-business-risk.pdf"
    )
    assert detail.pdf_pages == 64
    assert detail.series == "1300", "侧栏的「BIS Working Paper 1300」用来核对抓到的是不是这一篇"
    assert detail.has_summary


def test_paper_page_keeps_body_jel_without_sidebar() -> None:
    page = """<div class="text__component"><h4>Abstract</h4><p>Body.</p>
      <p>JEL classification: E52, F31</p></div>"""
    detail = bis.parse_publication_detail(page)
    assert detail.abstract == "Body."
    assert detail.jel_codes == ["E52", "F31"], "没有侧栏 JEL 链接时不能把正文里的 JEL 清空"
    assert detail.pdf_url == ""


def test_listing_counts_appendices_and_rejects_unnumbered_papers(lang) -> None:
    stubs, total, _, supplements = bis.parse_publications_page(
        _listing(_card(), _card(series=None, title="Online appendix to Example"))
    )
    assert (len(stubs), total, supplements) == (1, 2, 1)
    with pytest.raises(ValueError, match=lang("no series number", "没有刊号")):
        bis.parse_publications_page(_listing(_card(series=None, title="A real paper")))


def test_listing_without_total_fails() -> None:
    with pytest.raises(ValueError, match="Displaying"):
        bis.parse_publications_page(_card())


def test_listing_date_tolerates_odd_formats(caplog, lang) -> None:
    assert bis._listing_date("3 Sept 2026") == "2026-09-03"
    assert bis._listing_date("3 September 2026") == "2026-09-03"
    assert bis._listing_date("someday") == ""
    assert lang("Unrecognized date", "认不出") in caplog.text


class _Pages:
    """按 ?page=N 返回预设的列表页。"""

    def __init__(self, pages: list[str]):
        self.pages = pages

    def __call__(self, request):
        import httpx

        page = int(request.url.params.get("page", "0"))
        return httpx.Response(200, text=self.pages[page])


def _client_for(pages: list[str], monkeypatch):
    import httpx

    monkeypatch.setattr(bis.config, "FETCH_DELAY_MS", 0)
    return httpx.Client(transport=httpx.MockTransport(_Pages(pages)))


@pytest.mark.parametrize("addresses", [("two-0", "two"), ("two", "two-0")])
def test_fetch_list_walks_all_pages_and_dedupes(monkeypatch, caplog, addresses) -> None:
    pages = [
        _listing(*(_card("2", href=f"/publications/{name}") for name in addresses), total=4, last_page=1),
        _listing(_card("1", href="/publications/one", date="1 Jan 2026"),
                 _card(series=None, title="Appendix to one"), total=4, last_page=1),
    ]
    requests: list[object] = []
    with _client_for(pages, monkeypatch) as session, bis.BisClient(session) as client:
        session.event_hooks["request"] = [requests.append]
        stubs = client.fetch_list()
    assert [s.series for s in stubs] == ["2", "1"]
    assert stubs[0].source_url.endswith("/two"), "同一刊号挂两个地址时用不带 -0 的那个"
    assert len(requests) == 2 and not caplog.records, "一切正常时每页只读一次，也没有什么可提醒的"


def test_fetch_list_fails_closed_on_incomplete_or_shifting_listing(monkeypatch, lang) -> None:
    short = [_listing(_card(), total=2)]
    with _client_for(short, monkeypatch) as session, bis.BisClient(session) as client:
        with pytest.raises(ValueError, match=lang("Incomplete", "不完整")):
            client.fetch_list()

    shifting = [_listing(_card("2"), total=2, last_page=1), _listing(_card("1"), total=3, last_page=1)]
    with _client_for(shifting, monkeypatch) as session, bis.BisClient(session) as client:
        with pytest.raises(ValueError, match=lang("changed while", "总数变了")):
            client.fetch_list()


# BIS 录入时的笔误：漏了刊号、刊号打重、标题空着、链到别处
ODD_ENTRIES = {
    "no number": ([_card(series=None, title="A real paper")], "no series number: A real paper"),
    "empty title": ([_card("7", title=" ", href="/publications/seven")], "has no title: /publications/seven"),
    "no title": ([_card("7", href="/publications/seven").replace("card-heading", "x")], "has no title: /publications/seven"),
    "no link": ([_card("7", title="One paper").replace(' href="/publications/example"', "")], "has no link: One paper"),
    "neither": ([_card("7").replace(' href="/publications/example"', "").replace("card-heading", "x")],
                "has no title: BIS Working Paper, No 7"),
    "elsewhere": ([_card("7", href="https://bis.example/x")], "links to another site: https://bis.example/x"),
    "taken number": ([_card("2", title="One paper"), _card("2", title="Another", authors="B. Other")],
                     "No 2 is listed for two different papers: One paper / Another"),
    "same authors, another date": ([_card("2", title="One paper"), _card("2", title="Another", date="1 Oct 2026")],
                                   "No 2 is listed for two different papers: One paper / Another"),
}


@pytest.mark.parametrize("odd, problem", ODD_ENTRIES.values(), ids=ODD_ENTRIES)
def test_one_odd_entry_does_not_hide_the_other_papers(monkeypatch, caplog, odd, problem) -> None:
    """为一条笔误停掉整期简报不值得；但要说出是哪一条。"""
    page = _listing(*odd, _card("3", href="/publications/three"), _card(series=None, title="Appendix to three"))
    with _client_for([page], monkeypatch) as session, bis.BisClient(session) as client:
        assert [stub.series for stub in client.fetch_list()] == ["3"]
        assert len(client.unreadable) == 1 and problem in client.unreadable[0]
        assert problem in caplog.text


@pytest.mark.parametrize("first, second", [
    ("two", dict(href="two-0", title="Example", date="1 Jan 2025", authors="")),       # 标题一样
    ("two", dict(href="two-0", title="Example: a second look")),                       # 作者和日期都一样
    ("two", dict(href="too", title="Example: a second look")),                         # 看不出哪一条是后加的，以先列出的为准
    ("two-0", dict(href="too-0", title="Example: a second look")),
])
def test_a_paper_listed_twice_counts_once(monkeypatch, first, second) -> None:
    page = _listing(_card("2", href=f"/publications/{first}"), _card("2", **{**second, "href": f"/publications/{second['href']}"}))
    with _client_for([page], monkeypatch) as session, bis.BisClient(session) as client:
        assert [(stub.series, stub.title) for stub in client.fetch_list()] == [("2", "Example")]
        assert client.unreadable == []


def test_many_odd_entries_mean_a_new_layout(monkeypatch) -> None:
    """放过几条的前提是绝大多数都读得出来。成片读不出来就是改版，要当失败报出来。"""
    odd = [_card(series=None, title=f"Paper {n}") for n in range(bis.MAX_UNREADABLE + 1)]
    for entries, fails in ((odd[1:], False), (odd, True)):
        with _client_for([_listing(_card(), *entries)], monkeypatch) as session, bis.BisClient(session) as client:
            if fails:
                with pytest.raises(ValueError, match="4 entries of the BIS listing cannot be read.*Paper 0"):
                    client.fetch_list()
            else:
                assert len(client.fetch_list()) == 1 and len(client.unreadable) == 3
    with _client_for([_listing(*odd[:2])], monkeypatch) as session, bis.BisClient(session) as client:
        with pytest.raises(ValueError, match="No papers could be parsed"):
            client.fetch_list()


def test_an_odd_entry_alone_on_the_last_page_is_still_one_entry(monkeypatch) -> None:
    pages = [_listing(_card("2"), total=2, last_page=1), _listing(_card(series=None, title="First paper"), total=2, last_page=1)]
    with _client_for(pages, monkeypatch) as session, bis.BisClient(session) as client:
        assert [stub.series for stub in client.fetch_list()] == ["2"] and len(client.unreadable) == 1
    empty = [pages[0], _listing(total=2, last_page=1)]
    with _client_for(empty, monkeypatch) as session, bis.BisClient(session) as client:
        with pytest.raises(ValueError, match="No papers could be parsed"):
            client.fetch_list()


def test_fetch_detail_prefers_new_paper_page(monkeypatch) -> None:
    import httpx

    seen: list[str] = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, text=PAPER_PAGE.read_text(encoding="utf-8"))

    monkeypatch.setattr(bis.config, "FETCH_DELAY_MS", 0)
    url = "https://www.bis.org/publications/working-paper-1300-aggregate-costs-uninsurable-business-risk"
    with httpx.Client(transport=httpx.MockTransport(handler)) as session, bis.BisClient(session) as client:
        detail = client.fetch_detail("/publ/work1300", url)
    assert seen == [url], "有新站地址时只抓论文页，不再碰已停用的旧接口"
    assert detail.pdf_pages == 64 and detail.has_summary


def test_fetch_detail_follows_legacy_redirect_to_new_page(monkeypatch) -> None:
    """旧站摘要页地址现在 301 到新站论文页；跟过去后按新站解析，不再碰已停用的 JSON 接口。"""
    import httpx

    new_url = "https://www.bis.org/publications/working-paper-1300-aggregate-costs-uninsurable-business-risk"
    seen: list[str] = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path == "/publ/work1300.htm":
            return httpx.Response(301, headers={"Location": new_url})
        return httpx.Response(200, text=PAPER_PAGE.read_text(encoding="utf-8"))

    monkeypatch.setattr(bis.config, "FETCH_DELAY_MS", 0)
    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport, follow_redirects=True) as session, \
            bis.BisClient(session) as client:
        detail = client.fetch_detail("/publ/work1300")
    assert seen == ["/publ/work1300.htm", urlparse_path(new_url)]
    assert detail.findings and detail.pdf_pages == 64


@pytest.mark.parametrize("address", [
    "https://bis.example/publications/working-paper-1300-costs",
    "https://www.bis.org/speeches/sp1300.htm",
    "//bis.example/publications/x",
])
def test_an_address_that_is_no_paper_page_is_never_requested(monkeypatch, address) -> None:
    """库里或列表上的地址不是 BIS 论文页时，退回按刊号拼出来的地址。"""
    import httpx

    seen: list[str] = []
    monkeypatch.setattr(bis.config, "FETCH_DELAY_MS", 0)
    transport = httpx.MockTransport(lambda request: seen.append(str(request.url)) or httpx.Response(404))
    with httpx.Client(transport=transport) as session, bis.BisClient(session) as client:
        assert client.fetch_detail("/publ/work1300", address) == bis.PaperDetail()
    assert seen == [bis.config.BIS_ABSTRACT_URL.format(path="/publ/work1300"), bis.config.BIS_DOC_JSON.format(path="/publ/work1300")]


def test_a_page_in_the_old_layout_still_counts(monkeypatch) -> None:
    """旧地址没有跳转、直接给出旧版页面时，照旧版解析，再用旧接口补上页数。"""
    import httpx

    old_page = (FIXTURES / "p1360.htm").read_text(encoding="utf-8")

    def handler(request):
        if request.url.path.endswith(".htm"):
            return httpx.Response(200, text=old_page)
        return httpx.Response(200, json={"pdf_pages": 71, "pdf_file_size": 1234})

    monkeypatch.setattr(bis.config, "FETCH_DELAY_MS", 0)
    with httpx.Client(transport=httpx.MockTransport(handler)) as session, bis.BisClient(session) as client:
        detail = client.fetch_detail("/publ/work1360")
    expected = bis.parse_abstract_page(old_page)
    assert detail.has_summary and (detail.focus, detail.abstract) == (expected.focus, expected.abstract)
    assert (detail.pdf_pages, detail.pdf_size_kb) == (71, 1234)


def urlparse_path(url: str) -> str:
    from urllib.parse import urlparse

    return urlparse(url).path



def _wrong_paper_page() -> str:
    """WP1242 的论文页（只换了侧栏刊号，结构和真实页面一样）。"""
    return PAPER_PAGE.read_text(encoding="utf-8").replace("BIS Working Paper 1300", "BIS Working Paper 1242")


def test_legacy_redirect_to_another_paper_is_rejected(monkeypatch, caplog) -> None:
    """2026-11-16 实测：/publ/work1323.htm 被 BIS 301 到了 WP1242 的页面。不能照单全收。"""
    import httpx

    wrong = "https://www.bis.org/publications/working-paper-1242-privacy-enhancing-technologies"

    def handler(request):
        if request.url.path == "/publ/work1323.htm":
            return httpx.Response(301, headers={"Location": wrong})
        return httpx.Response(200, text=_wrong_paper_page())

    monkeypatch.setattr(bis.config, "FETCH_DELAY_MS", 0)
    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport, follow_redirects=True) as session, \
            bis.BisClient(session) as client:
        detail = client.fetch_detail("/publ/work1323")
    assert detail == bis.PaperDetail(moved_to="1242"), "别的论文的摘要和 PDF 不能记到 WP1323 名下"
    assert "WP1242" in caplog.text


def test_legacy_redirect_without_a_readable_number_is_not_called_moved(monkeypatch) -> None:
    """页面上认不出刊号时只是不采用，不能断定「跳错了」（那会清掉这篇的链接）。"""
    import httpx

    page = PAPER_PAGE.read_text(encoding="utf-8").replace("BIS Working Paper 1300", "Publication").replace("working-paper-1300-", "")

    def handler(request):
        if request.url.path == "/publ/work1300.htm":
            return httpx.Response(301, headers={"Location": "https://www.bis.org/publications/x"})
        return httpx.Response(200, text=page)

    monkeypatch.setattr(bis.config, "FETCH_DELAY_MS", 0)
    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport, follow_redirects=True) as session, \
            bis.BisClient(session) as client:
        assert client.fetch_detail("/publ/work1300") == bis.PaperDetail()


def test_new_page_declaring_another_number_is_rejected(monkeypatch) -> None:
    import httpx

    monkeypatch.setattr(bis.config, "FETCH_DELAY_MS", 0)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=_wrong_paper_page()))
    with httpx.Client(transport=transport) as session, bis.BisClient(session) as client:
        detail = client.fetch_detail("/publ/work1300", "https://www.bis.org/publications/some-paper")
    assert detail == bis.PaperDetail()


def test_broken_test_pdf_link_is_not_stored() -> None:
    """2026-11-16 实测：WP1287 的页面只挂着 working-paper-4444-test-cloned.pdf，标「PDF (0 Pages)」，404。"""
    import re

    page = PAPER_PAGE.read_text(encoding="utf-8").replace("BIS Working Paper 1300", "BIS Working Paper 1287")
    page = re.sub(r'href="[^"]+\.pdf"', 'href="https://www.bis.org/publications/working-paper-4444-test-cloned.pdf"', page)
    page = page.replace("PDF (64 Pages)", "PDF (0 Pages)")
    detail = bis.parse_publication_detail(page)
    assert detail.series == "1287"
    assert detail.pdf_url == "" and detail.pdf_pages is None, "死链不存，网页会退回显示论文页"
    assert detail.has_summary, "正文照常解析"


def test_pdf_link_named_for_another_paper_is_skipped() -> None:
    page = PAPER_PAGE.read_text(encoding="utf-8").replace(
        "working-paper-1300-aggregate-costs-uninsurable-business-risk.pdf",
        "working-paper-1299-something-else.pdf",
    )
    assert bis.parse_publication_detail(page).pdf_url == ""


# ---------------------------------------------------------------- 2026-12-25 的真实页面
# 由 tools/check_live.py --save 存下：标签结构原样保留，段落截短（测试只需要结构）。
@pytest.mark.parametrize("series, headings", [
    ("1380", "三个 h2 加一个 h3"),
    ("1381", "四个 h2"),
    ("1404", "四个 h3，没有关键词"),
])
def test_all_sections_survive_whatever_heading_level_bis_uses(series, headings, caplog) -> None:
    """只认 h3/h4 时，WP1381 四段会丢掉三段，而且没有任何报错。"""
    page = (FIXTURES / f"paper_wp{series}.html").read_text(encoding="utf-8")
    with caplog.at_level("WARNING"):
        detail = bis.parse_publication_detail(page)
    for name in ("focus", "contribution", "findings", "abstract"):
        text = getattr(detail, name)
        assert len(text) > 100, f"WP{series}（{headings}）缺 {name}"
        assert not text.lower().startswith(("focus", "contribution", "findings", "abstract"))
    assert detail.series == series
    assert detail.jel_codes and detail.pdf_pages and detail.pdf_url.endswith(".pdf")
    assert not caplog.records, "四段齐全时不该有告警"


def test_bold_paragraphs_used_as_headings_also_split() -> None:
    page = ('<div class="text__component"><p><strong>Focus</strong></p><p>What it asks.</p>'
            '<p><b>Findings:</b></p><p>A <strong>focus</strong> on results.</p>'
            '<p class="x"><strong>Abstract</strong>:</p><p>The body.</p></div>')
    detail = bis.parse_publication_detail(page)
    assert detail.focus == "What it asks."
    assert detail.findings == "A focus on results.", "正文里的加粗词不能当成小标题"
    assert detail.abstract == "The body."


def test_missing_sections_are_reported_and_metadata_is_only_an_excerpt(caplog, lang) -> None:
    summary = "We study banks &amp; their funding costs in a panel of advanced economies."
    page = (f'<html><head><meta name="abstract" content="{summary}"></head><body>'
            '<div class="text__component"><h4>Focus</h4><p>Only this.</p></div></body></html>')
    with caplog.at_level("WARNING"):
        detail = bis.parse_publication_detail(page)
    assert detail.focus == "Only this."
    assert detail.abstract == "", "元数据里的短摘要和正文不是一回事，存成摘要就再也不会去补真的了"
    assert detail.teaser == "We study banks & their funding costs in a panel of advanced economies."
    assert lang("missing sections: contribution, findings, abstract",
                "缺少板块：contribution, findings, abstract") in caplog.text


def test_body_before_the_first_known_heading_is_reported(caplog, lang) -> None:
    with caplog.at_level("WARNING"):
        bis.parse_sections(f"<p>{'Lost text. ' * 20}</p><h4>Abstract</h4><p>Body.</p>")
    assert lang("before the first recognized heading was dropped", "第一个认得的小标题之前还有正文") in caplog.text


def test_december_listing_parses_with_clean_titles() -> None:
    page = (FIXTURES / "listing_2026-12-25.html").read_text(encoding="utf-8")
    stubs, total, last_page, supplements = bis.parse_publications_page(page)
    assert (total, last_page, supplements) == (1414, 141, 0), "总数写法变成了 1-10（没有空格）"
    assert len(stubs) == 10
    assert all(s.title == " ".join(s.title.split()) and s.authors and s.pub_date for s in stubs)


def test_listing_titles_and_names_lose_stray_whitespace() -> None:
    """列表里约五分之一的标题带连续空格或尾空格，不归一的话按原文搜索会漏。"""
    stubs, *_ = bis.parse_publications_page(
        _listing(_card(title="Inflation  and\n   exchange rates ", authors=" Ana  Researcher "))
    )
    assert stubs[0].title == "Inflation and exchange rates"
    assert stubs[0].authors == ["Ana Researcher"]


def test_last_listing_page_reaches_the_first_paper() -> None:
    page = (FIXTURES / "listing_last_page.html").read_text(encoding="utf-8")
    stubs, total, last_page, _ = bis.parse_publications_page(page)
    assert (total, last_page) == (1414, 0), "最后一页没有 Last 链接，页数只能看第一页"
    assert [s.series for s in stubs] == ["4", "3", "2", "1"]
    assert stubs[-1].pub_date == "1980-04-01"


# ---------------------------------------------------------------- 2018 年以前的论文
def test_papers_without_section_headings_keep_their_whole_abstract(caplog) -> None:
    """WP163（2004 年）：没有小标题，元数据里只有「Abstract of BIS Working Papers No. 163」。"""
    page = (FIXTURES / "paper_wp163.html").read_text(encoding="utf-8")
    with caplog.at_level("WARNING"):
        detail = bis.parse_publication_detail(page)
    assert detail.abstract.startswith("Rating collateralised debt obligations (CDOs), which are based on tranched pools of credit")
    assert detail.teaser == "", "占位句不是摘要"
    assert detail.jel_codes == ["C15", "G11", "G15", "G20"], "「JEL classification numbers:」，句末的句号不算"
    assert detail.keywords == ["Collateralised debt obligations", "credit risk modelling", "rating agencies"], (
        "关键词在排版换行处断成了两行")
    assert "Keywords" not in detail.abstract and "JEL" not in detail.abstract
    assert not caplog.records, "旧格式本来就只有一段，不该报缺板块"


def test_a_page_without_its_text_block_is_not_complete(caplog) -> None:
    """元数据还在、正文没了：不能算抓到了摘要，否则再也不会去补。"""
    page = (FIXTURES / "paper_wp1404.html").read_text(encoding="utf-8")
    without = re.sub(r'<div class="text__component">.*?</div>', "", page, flags=re.S)
    assert without != page
    with caplog.at_level("WARNING"):
        detail = bis.parse_publication_detail(without)
    assert not detail.has_summary and len(detail.teaser) > 60
    assert detail.pdf_url and detail.series == "1404"
    assert "missing sections" in caplog.text


@pytest.mark.parametrize("text, expected", [
    ("Abstract of BIS Working Papers No 411 We examine how financial cycles affect the economy.",
     "We examine how financial cycles affect the economy."),
    ("BIS Working Papers No 453: Monetary policymakers would benefit from a measure of inflation.",
     "Monetary policymakers would benefit from a measure of inflation."),
    ("BIS Working Papers No 401. Corporate bond issuers in Asia have often had a choice.", "Corporate bond issuers in Asia have often had a choice."),
    (". In recent years the Bank of Mexico has made a series of interventions.", "In recent years the Bank of Mexico has made a series of interventions."),
    ("\ufeffRegulators rely on supervisory\u200b technologies in Fi\x02nance.", "Regulators rely on supervisory technologies in Finance."),
    ("by Stefania D'Amico, Don H Kim and Min Wei of the Board", ""),
    ("By combining two sources of data, we show how banks lend.", "By combining two sources of data, we show how banks lend."),
    ('BIS Working Papers No 837 "Bad bank resolutions and bank lending", January 2020.', ""),
    ('"Whatever it takes" was said in July 2012. We ask what it did.', '"Whatever it takes" was said in July 2012. We ask what it did.'),
    ("Abstract of BIS Working Papers No. 162", ""),
    ("Abstract of BIS Working Papers No. 162 See the PDF.", ""),
    ("Abstract of BIS Working Papers No. 162 Author: David Lebow and a colleague at the BIS", ""),
    ("Focus Payment systems in emerging markets are changing fast.", "Payment systems in emerging markets are changing fast."),
    ("Abstract reasoning is what we test in a laboratory experiment.", "Abstract reasoning is what we test in a laboratory experiment."),
])
def test_excerpts_drop_the_notice_bis_puts_in_front(text, expected) -> None:
    assert bis.excerpt(text) == bis.excerpt(bis.excerpt(text)) == expected


def test_sub_headings_stay_inside_their_section(caplog) -> None:
    body = ("<h3>Summary</h3><h4>Focus</h4><p>Q.</p><h4>Findings</h4><p>First.</p><h5>Robustness</h5><p>Second.</p>"
            "<h4>Policy box</h4><p>Dropped.</p><h4>Abstract</h4><p>Body.</p>")
    with caplog.at_level("WARNING"):
        detail = bis.parse_sections(body)
    assert detail.findings == "First. Robustness Second."
    assert (detail.focus, detail.abstract) == ("Q.", "Body.")
    assert "policy box" in caplog.text, "同一级的陌生标题仍然要报，不能并进上一个板块"


def test_text_after_the_jel_line_in_one_paragraph_is_kept() -> None:
    detail = bis.parse_sections("<h4>Abstract</h4><p>One.<br>JEL Codes: E52,<br>F31<br>Two more sentences follow here.</p>")
    assert (detail.jel_codes, detail.abstract) == (["E52", "F31"], "One. Two more sentences follow here.")


# ---------------------------------------------------------------- 页面上的坏数据
@pytest.mark.parametrize("url", [
    "javascript://www.bis.org/%0aalert(1)", "https://www.bis.org.example.com/x", "//evil.example/x", "http://[www.bis.org/x",
    "https://evil.example\\@www.bis.org/x.pdf", "https://someone@www.bis.org/x.pdf",
])
def test_only_real_bis_addresses_are_accepted(url) -> None:
    assert not bis._same_host(url)
    with pytest.raises(ValueError):
        bis.parse_publications_page(_listing(_card(href=url)))


def test_a_listing_card_without_a_title_fails_the_check() -> None:
    """标题的结构一变，1400 篇的标题会全部被空串盖掉。"""
    with pytest.raises(ValueError, match="no title"):
        bis.parse_publications_page(_listing(_card(title=" ")))


def test_a_listing_page_without_papers_fails_the_check() -> None:
    """卡片的结构变了：总数还在，论文却一篇都认不出来。只有附录的一页是正常的。"""
    with pytest.raises(ValueError, match="No papers could be parsed"):
        bis.parse_publications_page(_listing(total=1403))
    assert bis.parse_publications_page(_listing(_card(series=None, title="Online appendix to Example"))) == ([], 1, 0, 1)


@pytest.mark.parametrize("line, items", [
    ("monetary policy, exchange rates.", ["monetary policy", "exchange rates"]),
    ("banks; lending, borrowing", ["banks", "lending, borrowing"]),
    ("bonds, the U.S.", ["bonds", "the U.S."]), ("banks, large; credit; prices.", ["banks, large", "credit", "prices"]),
    (" , ", []),
])
def test_the_last_keyword_loses_its_period_but_an_abbreviation_does_not(line, items) -> None:
    assert bis._split_csv(line) == items


def test_codes_below_the_last_section_are_found() -> None:
    detail = bis.parse_sections("<h4>Abstract</h4><p>Body.</p><h4>Policy box</h4><p>More.</p>"
                                "<p>JEL classification: E52</p><p>Keywords: banks, credit</p>")
    assert (detail.abstract, detail.jel_codes, detail.keywords) == ("Body.", ["E52"], ["banks", "credit"])


def test_codes_in_the_abstract_survive_a_section_below_it() -> None:
    detail = bis.parse_sections("<h4>Abstract</h4><p>Body.</p><p>JEL classification: E52</p><p>Keywords: banks</p>"
                                "<h4>Policy box</h4><p>More.</p>")
    assert (detail.jel_codes, detail.keywords) == (["E52"], ["banks"])
    detail = bis.parse_sections("<h4>Abstract</h4><p>Body.</p><p>JEL classification: E52</p><h4>Policy box</h4><p>More.</p>")
    assert (detail.jel_codes, detail.keywords) == (["E52"], [])


@pytest.mark.parametrize("link, sidebar, found", [
    ('<a href="/publications/costs-of-risk.pdf">PDF</a>', "BIS Working Paper 1404", ("costs-of-risk.pdf", None)),
    ('<a href="/publications/costs-of-risk.pdf" title="PDF (12 Pages)">PDF</a>', "", ("costs-of-risk.pdf", 12)),
    ('<a href="/publications/costs-of-risk.pdf">\n  PDF (12 Pages)\n</a>', "BIS Working Paper 1404", ("costs-of-risk.pdf", 12)),
    ('<a href="/publications/working-paper-1404-costs.pdf">PDF (12 Pages)</a>', "", ("working-paper-1404-costs.pdf", 12)),
    ('<a href="/publications/working-paper-1404-costs.pdf">Download the paper</a>', "", ("working-paper-1404-costs.pdf", None)),
    ('<a href="/publications/working-paper-1404-costs.PDF?v=2" title="PDF (12 Pages)"></a>', "", ("working-paper-1404-costs.PDF?v=2", 12)),
    ('<a href="/publications/terms-of-use.pdf">Terms</a><a href="/publications/annual-report-2026.pdf">Annual report</a>', "", ("", None)),
    ('<a href="/publications/costs.pdf">PDF (9 Pages)</a><a href="/publications/working-paper-1404-online-appendix.pdf">PDF (5 Pages)</a>'
     '<a href="/publications/working-paper-1404-costs.pdf">PDF (12 Pages)</a><a href="/publications/working-paper-1404-old.pdf">PDF (3 Pages)</a>',
     "BIS Working Paper 1404", ("working-paper-1404-costs.pdf", 12)),
    ('<a href="/publications/costs-of-risk.pdf" title="PDF (12 Pages)">PDF (12 Pages)</a>'
     '<a href="/publications/working-paper-1404-online-appendix.pdf" title="PDF (5 Pages)">PDF (5 Pages)</a>',
     "BIS Working Paper 1404", ("costs-of-risk.pdf", 12)),
    ('<a href="/publications/working-paper-1404-supp.pdf" title="PDF (40 Pages)">PDF (40 Pages)</a>'
     '<a href="/publications/costs-of-risk.pdf" title="PDF (12 Pages)">PDF (12 Pages)</a>',
     "BIS Working Paper 1404", ("costs-of-risk.pdf", 12)),
    ('<a href="/publications/working-paper-1404-online-appendix.pdf" title="PDF (5 Pages)">PDF (5 Pages)</a>',
     "BIS Working Paper 1404", ("", None)),
    ('<a href="/publications/working-paper-1404-annex.pdf" title="PDF (8 Pages)">PDF (8 Pages)</a>',
     "BIS Working Paper 1404", ("", None)),
    ('<a href="/publications/working-paper-1404-suppl.pdf" title="PDF (40 Pages)">PDF (40 Pages)</a>',
     "BIS Working Paper 1404", ("", None)),
    ('<a href="/publications/working-paper-1404-sup.pdf" title="PDF (8 Pages)">PDF (8 Pages)</a>',
     "BIS Working Paper 1404", ("", None)),
    ('<a href="/publications/working-paper-1404-annex.pdf" title="PDF (8 Pages)">PDF (8 Pages)</a>'
     '<a href="/publications/working-paper-1404-costs.pdf" title="PDF (12 Pages)">PDF (12 Pages)</a>',
     "BIS Working Paper 1404", ("working-paper-1404-costs.pdf", 12)),
    ('<a href="/publications/working-paper-1404-costs.pdf" title="PDF (12 Pages)">PDF (12 Pages)</a>'
     '<a href="/publications/working-paper-1404-annex.pdf" title="PDF (8 Pages)">PDF (8 Pages)</a>',
     "BIS Working Paper 1404", ("working-paper-1404-costs.pdf", 12)),
    ('<a href="/publications/working-paper-1404-suppl.pdf" title="PDF (40 Pages)">PDF (40 Pages)</a>'
     '<a href="/publications/working-paper-1404-costs.pdf" title="PDF (12 Pages)">PDF (12 Pages)</a>',
     "BIS Working Paper 1404", ("working-paper-1404-costs.pdf", 12)),
    ('<a href="/publications/working-paper-1404-costs.pdf" title="PDF (12 Pages)">PDF (12 Pages)</a>'
     '<a href="/publications/working-paper-1404-suppl.pdf" title="PDF (40 Pages)">PDF (40 Pages)</a>',
     "BIS Working Paper 1404", ("working-paper-1404-costs.pdf", 12)),
    ('<a href="/publications/supply-of-credit.pdf" title="PDF (12 Pages)">PDF (12 Pages)</a>',
     "BIS Working Paper 1404", ("supply-of-credit.pdf", 12)),
])
def test_pdf_link_without_a_number_or_a_page_count(link, sidebar, found) -> None:
    page = (f'<div class="publication-sidebar__tags">{sidebar}</div><h6 class="publication-sidebar__heading">Topics</h6>'
            f'{link}<div class="text__component"><h4>Abstract</h4><p>Body.</p></div>')
    detail = bis.parse_publication_detail(page)
    assert (detail.pdf_url.rpartition("/")[2], detail.pdf_pages, detail.topics) == (*found, [])
    assert detail.series == ("1404" if sidebar or "1404" in found[0] else "")


PARTS = {"Focus": "What we ask.", "Contribution": "What is new.", "Findings": "What we find.", "Abstract": "In short."}


def _section(name: str) -> str:
    return f"<h4>{name}</h4><p>{PARTS[name]}</p>"


@pytest.mark.parametrize("blocks", [
    [_section(name) for name in PARTS],                                                    # each in a block of its own
    ["".join(map(_section, PARTS)).replace("</h4>", "</h4><h4>&nbsp;</h4><h3><b></b></h3>")],      # left behind by an editor
    ["".join(map(_section, PARTS)).replace("is new", "</p><h4></h4><p>is new")],
    ["".join(map(_section, PARTS)).replace("we find.", "</p><h4>Findings</h4><p>we find.")],          # one heading twice
    ["".join(map(_section, PARTS)).replace("<p>What we find.", "<h5>What we</h5><p>find.")],          # a sub-heading first
    ["".join(map(_section, PARTS)) + '<div class="text__component">' + _section("Abstract") + "</div>"],
    ["".join(map(_section, PARTS)), "".join(map(_section, PARTS))],                         # a copy for phones
    ["".join(map(_section, PARTS)).replace("is new.", "</p><h5>is</h5><p>new.")] * 2,
    [_section("Focus") + _section("Contribution") + '<h4>Findings</h4><div class="text__component"><p>What we find.</p>' + _section("Abstract") + "</div>"],
    ["<p>Read our terms of use.</p>", "".join(map(_section, PARTS)), "<h4>Related</h4><p>Something else.</p>"],
    ["".join(map(_section, PARTS)), "<p>Read our terms of use.</p>"],
    [_section("Abstract") + _section("Focus") + _section("Contribution") + _section("Findings") + "<p>JEL classification: E52, F31</p><p>Keywords: money</p>"],
])
def test_no_text_is_lost_or_doubled_however_the_page_is_cut(blocks, caplog) -> None:
    detail = bis.parse_publication_detail("".join(f'<div class="text__component">{block}</div>' for block in blocks))
    assert {name: getattr(detail, name.lower()) for name in PARTS} == PARTS
    assert (detail.jel_codes, detail.keywords) == ((["E52", "F31"], ["money"]) if "JEL" in blocks[0] else ([], []))


def test_a_notice_above_the_text_does_not_hide_it() -> None:
    page = ('<div class="text__component"><h4>Update</h4><p>Revised in May 2026.</p></div>'
            '<div class="text__component"><h4>Focus</h4><p>Q.</p><h4>Abstract</h4><p>Body.</p></div>')
    detail = bis.parse_publication_detail(page)
    assert (detail.focus, detail.abstract) == ("Q.", "Body.")


def test_metadata_in_an_unexpected_form_is_not_stored() -> None:
    page = (FIXTURES / "paper_wp1404.html").read_text(encoding="utf-8")
    good = bis.parse_publication_detail(page)
    assert re.fullmatch(r"2026-\d\d-\d\d", good.pub_date) and good.pdf_url.startswith("https://www.bis.org/")
    changed = page.replace(f'content="{good.pub_date}"', 'content="Tuesday"').replace(good.pdf_url, "https://files.example.com/working-paper-1404.pdf")
    assert changed.count("files.example.com") and changed.count("Tuesday")
    detail = bis.parse_publication_detail(changed)
    assert (detail.pub_date, detail.pdf_url, detail.pdf_pages) == ("", "", None), "PDF 只认 BIS 自己网站上的"


def test_zero_page_pdf_is_skipped_whatever_its_name() -> None:
    page = (FIXTURES / "paper_wp1404.html").read_text(encoding="utf-8")
    pages = bis.parse_publication_detail(page).pdf_pages
    broken = page.replace(f"({pages} Pages)", "(0 Pages)")
    assert broken != page
    assert bis.parse_publication_detail(broken).pdf_url == ""
