"""搜索和筛选：首页、接口共用同一套条件。"""
from __future__ import annotations

import html
import json
import re
import signal
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import pytest

from app import db, ranking, scoring, search, summaries
from app.bis import PaperDetail, PaperStub
from app.search import Filters

from test_pages import client  # noqa: F401


@pytest.fixture
def conn(tmp_path):
    papers = [
        ("1404", "The term structure of dollar funding", ["Peter Hördahl"], "2026-12-15", ["E43", "F31"], ["Exchange rates"], 60),
        ("1403", "Bank capital & 100% risk weights", ["Søren Jørgensen"], "2026-11-30", ["G21 - Banks; Mortgages"], ["Banking"], 30),
        ("1310", "Funding structures of dollar banks in the long term", ["A. Lee"], "2025-12-01", ["E52"], ["exchange rates"], 10),
        ("42", "Inflation targeting", [], "1997-05-01", [], [], None),
    ]
    with db.session(tmp_path / "s.db") as store:
        summaries.init(store)
        for series, title, authors, date, jel, topics, points in papers:
            path = f"/publ/work{series}"
            db.insert_stub(store, PaperStub(path, series, title, authors, date), baseline=True)
            if points is not None:
                detail = PaperDetail(abstract=f"Text {series}.", contribution="A new data set", jel_codes=jel, topics=topics)
                db.update_detail(store, path, detail, relevance=points, relevance_why="x")
        store.commit()
        yield store


def _found(conn, **filters) -> list[str]:
    rows = db.list_papers(conn, Filters(**filters))
    assert db.count_papers(conn, Filters(**filters)) == len(rows)
    return [row["series"] for row in rows]


@pytest.mark.parametrize("query, expected", [
    ("term structure dollar", ["1404", "1310"]), ("dollar term structure", ["1404", "1310"]),
    ('"term structure"', ["1404"]), ("“term structure” dollar", ["1404"]), ('"structure term"', []),
    ('"term structure', ["1404", "1310"]), ("funding, dollar.", ["1404", "1310"]), ("dollar inflation", []),
    ("hordahl", ["1404"]), ("HÖRDAHL peter", ["1404"]), ("jorgensen", ["1403"]), ("data set", ["1404", "1403", "1310"]),
    ("100%", ["1403"]), ("%", ["1403"]), ("_", []), ("capital & weights", ["1403"]), ("e52", ["1310"]),
    ("1404", ["1404"]), ("No 1404", ["1404"]), ("wp1404", ["1404"]), ("#1404", ["1404"]), ("Working Paper No. 42", ["42"]),
    ("no 0042", ["42"]), ("no 4", []), ("42", ["42"]), ('"data set text"', []), ("", ["1404", "1403", "1310", "42"]), (" \u00a0\u200b ", ["1404", "1403", "1310", "42"]),
    ("dollar\u00a0fun\u200bding", ["1404", "1310"]), ("'; DROP TABLE papers; --", []),
])
def test_words_match_in_any_order(conn, query, expected) -> None:
    assert _found(conn, q=query) == expected


def test_typographic_variants_do_not_matter(conn) -> None:
    db.insert_stub(conn, PaperStub("/publ/work7", "7", "Forward\u2011looking banks’ “safe” assets", [], "1990-01-01"), baseline=True)
    assert _found(conn, q="forward-looking banks' safe") == ["7"]
    assert _found(conn, q="Forward\u2013looking") == ["7"]


WORDS = [
    # 查询，应该找到的文字，不该找到的文字
    ("bank", ["Banks", "banking", "the bank’s"], ["bankruptcy", "embankment"]),
    ("banks", ["bank", "banks"], ["bankrupt"]),
    ("repo", ["repos", "repo-rate"], ["we report", "reported"]),
    ("fund", ["funds", "funding"], ["fundamental"]),
    ("crypto", ["cryptoassets"], ["encrypted"]),
    ("policy", ["policies", "policymakers"], ["police"]),
    ("currencies", ["currency"], ["current"]),
    ("crisis", ["crises"], ["cristal"]), ("crises", ["crisis"], ["cries"]),
    ("premium", ["premia", "premiums"], ["premier"]),
    ("hedge", ["hedging", "hedged"], ["hedonic"]),
    ("swap", ["swaps", "swapped"], ["swamp"]),
    ("losses", ["loss"], ["lost"]), ("news", ["news"], ["new"]), ("cases", ["case"], ["castle"]),
    ("AI", ["AI", "AI-based"], ["aim", "said", "ai"]), ("ai", ["AI"], ["aim"]),
    ("US", ["the US economy", "U.S. banks", "US-China"], ["it allows us to", "focus"]), ("us", ["US", "us"], ["use"]),
    ("U.S.", ["US"], ["us"]), ("SMEs", ["an SME"], ["smell"]), ("EMs", ["EM bonds"], ["them", "emerging"]),
    ("US TREASURY MARKET", ["the US Treasury market"], ["the US market"]), ("BANK OF ITALY", ["the Bank of Italy"], ["the Bank of Spain"]),
    ("E5", ["E52", "E58 - Central Banks"], ["E4"]), ("19", ["19 countries"], ["1990"]), ("3.5", ["3.5 percent"], ["35", "3 or 5"]),
    ("co-movement", ["comovement", "co-movement"], ["movement"]), ("cross-border", ["cross border flows"], ["cross the border"]),
    ("R&D", ["R&D"], ["red"]), ("O'Neill", ["O’Neill"], ["Neill"]), ("China's", ["China"], ["Chinchilla"]), ("Li", ["Li, Wei"], ["policy"]),
    ("*coin", ["stablecoins"], ["coincide"]), ("eur*", ["Eurosystem"], ["neuro"]), ("a**b", ["ab"], ["a b"]),
    ("basis", ["the basis trade"], ["based on", "Basel", "baseline"]), ("theses", ["thesis", "theses"], ["these"]),
    ("bases", ["base", "a wide basis"], ["Basel"]), ("Paris", ["Paris"], ["comparison"]),
    ("inves", ["investment"], ["invented"]), ("mechanis", ["mechanisms"], ["mechanical"]), ("chris", ["Christian"], ["chronic"]),
    ("C. Borio", ["Claudio Borio"], ["Borio"]), ("Borio, C", ["Claudio Borio"], ["Mario Draghi"]), ("Basel-I", ["Basel I"], ["Basel III"]),
    ("M&A", ["M&A", "M & A"], ["Guonan Ma", "MA"]), ("G-20", ["G-20", "G20"], ["20"]), ("CB-LMs", ["CB-LMs", "CB-LM"], ["LMs"]),
    ("r*", ["the natural rate (r*)", "r\u2217"], ["rates", "r"]), ('"r*"', ["r* fell"], ["rates"]),
    ("s*o*n", ["stabilisation"], ["so on"]), ("co-*", ["co-movement"], ["movement"]), ("*-*-*-basis", ["basis"], ["spread"]),
    ('"rate * inflation"', ["rates and the rate of inflation"], ["rate inflation", "rate of low inflation"]),
    ('"interest rate"', ["interest rate", "interest-rate risk"], ["interest rates", "rate of interest"]),
    ('"bank"', ["a bank."], ["banks"]), ('"Bordier, Angelo"', ["Cara Bordier, Angelo Ranaldo"], ["Angelo Bordier"]),
    ("monetary/policy", ["monetary policy", "policy, monetary"], ["monetary"]), ("mone\u00adtary", ["monetary"], ["money"]),
    ("拨备、信贷", ["信贷与拨备"], ["拨备"]), ("拨备", ["银行拨备政策"], ["准备"]), ("“货币政策”", ["货币政策传导"], ["货币 与 政策"]),
    ("AI模型", ["用AI模型预测"], ["模型"]), ("AI和模型", ["AI和模型"], ["AI模型"]), ("US和UK", ["the UK and the US"], ["the UK"]),
    ("u.s. dollar", ["the US dollar", "the U.S. dollar"], ["it lets us use the dollar"]), ("u.k.", ["the UK"], ["duke"]),
    ("supply and demand", ["demand, supply"], ["demand"]), ('"supply and demand"', ["supply and demand"], ["demand and supply"]),
    ("and", ["bread and butter"], ["bread"]), ("JEL E52", ["E52"], ["E5"]), ("jel codes: e52", ["E52"], ["JEL codes"]), ("jel", ["JEL"], ["E52"]),
    ("evid- ence", ["evidence"], ["ence"]), ("short- and long-term", ["short- and long-term rates"], ["long-term rates"]),
    ("a fear of crises1", ["a fear of crises"], ["fear of crisps"]), ("crises1", ["crises1"], ["crises"]),
    # 英式和美式拼写，连写和带连字符
    ("globalization", ["globalisation"], ["global"]), ("globalize", ["globalised"], ["global"]), ("globaliz", ["globalised"], ["global"]), ("analyse", ["analyzed"], ["analogy"]),
    ("labor", ["labour markets"], ["elaborate"]), ("behaviours", ["behavior"], ["behave"]), ("financial centers", ["a financial centre"], ["financial cents"]),
    ("signaling", ["signalling"], ["sign"]), ("programmes", ["a program"], ["progress"]), ('"labor market"', ["the labour market"], ["labour markets"]),
    ("passthrough", ["pass-through"], ["pass through"]), ("nonbank", ["non-banks"], ["no bank"]), ("covid19", ["COVID-19"], ["covid"]),
]


@pytest.mark.parametrize("query, found, missed", WORDS, ids=[row[0] for row in WORDS])
def test_words_are_found_in_their_usual_forms(query, found, missed) -> None:
    """按子串找时，AI 会找到 aim 和 said，repo 会找到 report。"""
    assert [text for text in found if not search._matches(query, "1", "", text)] == []
    assert [text for text in missed if search._matches(query, "1", "", text)] == []


def test_names_can_be_typed_in_other_ways(conn) -> None:
    """BibTeX 和报刊里的作者常写成全大写或首字母缩写；从 PDF 里复制出来的重音是单独的字符。"""
    db.insert_stub(conn, PaperStub("/publ/work7", "7", "Forward guidance", ["Dong He", "Li Lian Ong", "Alexander Geršl"], "1990-01-01"), baseline=True)
    for query in ("DONG HE", "D. He", "He, D", "LI LIAN ONG", "Gersl", "Ger\u0161l", '"Alexander Gers\u030cl"', "Gers\u030cl"):
        assert _found(conn, q=query) == ["7"], query
    assert _found(conn, q="DONG HO") == []


def test_authors_are_found_the_way_papers_are_cited(conn) -> None:
    """“Borio (2014)”以前一篇都找不到，或者找到一篇正文里恰好提到 2014 的。"""
    names = ["Claudio Borio", "Hyun Song Shin", "Jean-Pierre Landau", "Rainer Böhme", "Sebastian Doerr", "Robert N McCauley"]
    db.insert_stub(conn, PaperStub("/publ/work7", "7", "Forward guidance", names, "2014-12-01"), baseline=True)
    for query in ("Borio (2014)", "Borio 2014", "Borio (2014a)", "Borio et al. (2014)", "Borio et al.(2014)", "borio et al", "Borio and Shin", "Borio & Shin (2014)",
                  "Borio, Shin, and Landau (2014)", "BORIO AND SHIN", "Borio-Shin", "Borio\u2013Shin (2014)", "Borio和Shin", "Borio等（2014年）", "Borio等人", "2014",
                  "H.S. Shin", "HS Shin", "hs shin", "HS SHIN", "Shin HS", "Shin, H.S.", "H. S. Shin", "J.-P. Landau", "JP Landau", "RN McCauley", "R.N. McCauley (2014)",
                  "Boehme", "Bohme", "Böhme", "Dörr", "Doerr", "Dorr"):
        assert _found(conn, q=query) == ["7"], query
    for query in ("Borio (2013)", "HT Shin", "SH Shin", "HS Borio", "PH Shin", "HS Landau", "Borio-Smith", '"Borio and Shin"', '"HS Shin"', "Boehmer", "HS", "Smith et al. (2014)"):
        assert _found(conn, q=query) == [], query


def test_a_page_without_a_number_in_its_address_is_found(conn) -> None:
    conn.execute("UPDATE papers SET abstract_url = 'https://www.bis.org/publications/bank-liquidity' WHERE series = '1403'")
    conn.execute("UPDATE papers SET abstract_url = '' WHERE series = '42'")
    for link in ("https://www.bis.org/publications/bank-liquidity", "www.bis.org/publications/bank-liquidity/", "http://bis.org/publications/bank-liquidity.pdf",
                 "https://www.bis.org/publications/bank-liquidity?m=1#top"):
        assert _found(conn, q=link) == ["1403"], link
    for link in ("https://www.bis.org/publications/", "https://www.bis.org/publications/bank_liquidity", "https://www.bis.org/publications/%", "https://www.bis.org/", "nothing like it"):
        assert _found(conn, q=link) == [], link


def test_the_usual_ways_to_write_a_paper_number() -> None:
    for query in ("1404", "No 1404", "no.1404", "#1404", "WP1404", "WP-1404", "WP No. 1404", "BIS WP 1404", "work1404", "Working Paper 1404",
                  "BIS Working Paper 1404", "BIS Working Papers No 1404", "BIS Working Papers, No 1404", "number 1404",
                  "https://www.bis.org/publ/work1404.htm", "https://www.bis.org/publications/working-paper-1404-the-term-structure",
                  "Nr 1404", "01404", "work1404.pdf", "work1404.htm", "Hördahl, P (2026): “The term structure”, BIS Working Papers, no 1404, December.",
                  "Hördahl, P. (2026). The term structure. BIS Working Papers No 1404. Bank for International Settlements."):
        assert search._matches(query, "1404", "", "x"), query
        assert not search._matches(query, "140", "", "x"), query
    assert not search._matches("crisis 2008", "2008", "", "x") and not search._matches("work 2008", "2008", "", "x")
    both = "BIS Working Papers No 1404 and BIS Working Papers No 1405"
    assert [number for number in ("140", "1404", "1405", "1406") if search._matches(both, number, "", "x")] == ["1404", "1405"]
    assert not search._matches("BIS working papers 2014 inflation", "2014", "", "x"), "没有 No 的是年份"
    assert not search._matches("G-20", "20", "", "x") and not search._matches('"10-K"', "10", "", "x"), "复合词里的数字不是刊号"


def test_all_that_the_notes_show_can_be_found_but_not_the_names_of_their_fields(conn) -> None:
    summaries.upsert(conn, {
        "series": "1404", "title_zh": "美元融资的期限结构", "method_and_data": "用 Bloomberg 数据做双重差分", "contribution": "首次分解期限溢价",
        "core_findings": ["溢价随波动上升"], "key_evidence": [{"anchor": "表 3", "number": "0.35", "detail": "系数显著", "coef": 0.35, "column": "第 4 列"}],
        "thesis": {"theme": "融资", "data_sources": "国泰安", "related_series": ["1403"], "research_gaps": ["回购市场"]},
        "review": {"status": "passed", "rounds": 3, "checked_at": "2026-07-19", "caveats": ["样本止于 2019 年"]},
    })
    for query in ("bloomberg", "双重差分", "分解期限溢价", "溢价随波动", "表 3", "系数显著", "国泰安", "回购市场", "样本止于"):
        assert _found(conn, q=query) == ["1404"], query
    for query in ("anchor", "coef", "related_series", "theme", '["', "detail", "第 4 列", "passed", "2026-07-19", "caveats"):
        assert _found(conn, q=query) == [], query
    assert _found(conn, q="1403") == ["1403"], "相关论文的刊号不算"


@pytest.mark.parametrize("jel, expected", [
    ("E52", ["1310"]), ("e5", ["1310"]), ("E", ["1404", "1310"]), ("e43 f31", ["1404"]), ("E43, E52", []),
    ("G21 - Banks; Mortgages", ["1403"]), ("mortgages", ["1403"]), ("5", ["1310"]), ("F3 ", ["1404"]), ("100%", []), ("%", []), ("_", []),
])
def test_jel_filter_matches_the_start_of_a_code(conn, jel, expected) -> None:
    assert _found(conn, jel=jel) == expected


def test_other_filters_combine(conn) -> None:
    assert _found(conn, year="2026") == ["1404", "1403"]
    assert _found(conn, topic="Exchange rates") == ["1404", "1310"]
    assert _found(conn, topic="Exchange") == [], "主题要整个对上"
    assert _found(conn, topic="exchange rates", year="2025", q="banks") == ["1310"]
    assert [_found(conn, tier=tier) for tier in ("high", "medium", "low")] == [["1404"], ["1403"], ["1310"]], "没评分的不算低"
    assert _found(conn, sort="relevance", view="scored") == ["1404", "1403", "1310"]
    conn.execute("UPDATE papers SET topics = 'broken' WHERE series = '42'")
    assert _found(conn, topic="Banking") == ["1403"]
    facets = db.facets(conn)
    assert list(facets["years"].items()) == [("2026", 2), ("2025", 1), ("1997", 1)]
    assert facets["topics"] == {"Banking": 1, "Exchange rates": 1, "exchange rates": 1}


def test_labels_filters_and_counts_agree_on_the_threshold(conn) -> None:
    rules = ranking.current()
    points = {"1404": rules.high, "1403": rules.high - 1, "1310": rules.medium, "42": rules.medium - 1}
    for series, score in points.items():
        conn.execute("UPDATE papers SET relevance = ?, relevance_why = 'x', detail_fetched = 1 WHERE series = ?", (score, series))
    assert {series: scoring.tier(score) for series, score in points.items()} == {"1404": "high", "1403": "medium", "1310": "medium", "42": "low"}
    assert db.facets(conn)["tiers"] == {"high": 1, "medium": 2, "low": 1}
    assert [_found(conn, tier=tier) for tier in ("high", "medium", "low")] == [["1404"], ["1403", "1310"], ["42"]]


def test_equal_papers_are_listed_newest_first(conn) -> None:
    """同一天的按刊号倒着排，而且按数字比：1000 在 999 前面。"""
    for series, date, score in (("998", "2024-01-05", 12), ("999", "2024-01-05", 12), ("1000", "2024-01-05", 12), ("1001", "2023-01-05", 12)):
        path = f"/publ/work{series}"
        db.insert_stub(conn, PaperStub(path, series, "Twins", [], date), baseline=True)
        conn.execute("UPDATE papers SET relevance = ?, relevance_why = 'x' WHERE path = ?", (score, path))
    for sort in ("date", "relevance", "arrival"):
        assert [row["series"] for row in db.list_papers(conn, Filters(q="twins", sort=sort))] == ["1000", "999", "998", "1001"], sort


@pytest.mark.parametrize("filters", [
    Filters(), Filters(q="dollar"), Filters(year="2026"), Filters(topic="exchange rates"), Filters(tier="high", q="dollar"),
    Filters(view="scored", year="2025"), Filters(jel="E", year="1997"), Filters(year="1850", topic="Gone", view="zh"),
])
def test_the_number_next_to_a_choice_is_what_it_shows(conn, filters) -> None:
    """数字要按当前的其他条件算，否则点进去和写的对不上。"""
    summaries.upsert(conn, {"series": "1404", "title_zh": "x"})
    facets = db.facets(conn, filters)
    for name, count in facets["years"].items():
        assert db.count_papers(conn, replace(filters, year=name)) == count
    for name, count in facets["tiers"].items():
        assert db.count_papers(conn, replace(filters, tier=name)) == count
    for name in facets["topics"]:                       # 主题不分大小写，同名的几种写法各算各的
        same = sum(count for other, count in facets["topics"].items() if other.lower() == name.lower())
        assert db.count_papers(conn, replace(filters, topic=name)) == same
    for view, name in (("", "total"), ("scored", "scored"), ("zh", "zh")):
        assert db.count_papers(conn, replace(filters, view=view)) == facets["views"][name]
    chosen = {filters.year, filters.topic.lower()} - {""}
    assert chosen <= facets["years"].keys() | {name.lower() for name in facets["topics"]}, "选中的那一项没有结果也要留在框里"


def test_a_pasted_wall_of_letters_is_answered(conn) -> None:
    """最坏的输入：300 个字符全是单个字母。"""
    assert _found(conn, q=" ".join("abcdefghijklmnopqrstuvwxyz" * 6)[:300]) == []
    assert len(search.terms(" ".join("abc" * 50))) == 3


@pytest.mark.parametrize("query", [
    "*-" * 60 + "q", "* " * 60 + "q", '"' + "* " * 60 + 'q"', "*a-" * 45 + "q", "a*" * 90 + "q", '"' + "a* " * 60 + 'q"', "a-" * 90 + "q", "/work1" * 30 + " q",
])
def test_no_query_keeps_the_service_busy(query) -> None:
    """正则回溯时 Python 不让出解释器：一个“*-*-*-*-*-*-q”曾让整个网站停住，只能强行结束进程。"""
    def too_slow(*args):
        raise AssertionError("这个搜索词用了两秒还没查完一篇论文")

    before = signal.signal(signal.SIGVTALRM, too_slow)
    signal.setitimer(signal.ITIMER_VIRTUAL, 2)          # 按占用的 CPU 时间算，机器忙的时候不会误报
    try:
        search._matches(query, "1", "", "a banana, an area - -- ... and aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa " * 20 + "q")
    finally:
        signal.setitimer(signal.ITIMER_VIRTUAL, 0)
        signal.signal(signal.SIGVTALRM, before)


def test_links_keep_the_other_filters() -> None:
    filters = Filters(q="a&b=c", jel="E5", year="2026", view="zh", sort="relevance")
    query = parse_qs(urlsplit(filters.link(view="", page=2)).query)
    assert query == {"q": ["a&b=c"], "jel": ["E5"], "year": ["2026"], "sort": ["relevance"], "page": ["2"]}
    assert Filters().link() == "/" and Filters(sort="relevance").link("/feed.atom") == "/feed.atom?sort=relevance"
    assert not Filters(sort="relevance").active and Filters(topic="x").active


# ---------------------------------------------------------------- 页面和接口
@pytest.fixture
def site(client):  # noqa: F811
    """启动时按规则重算过分数，这里固定成中档。"""
    with db.session() as store:
        store.execute("UPDATE papers SET relevance = 30, topics = '[\"Debt & <credit>\"]' WHERE series = '1366'")
        db.insert_stub(store, PaperStub("/publ/work1369", "1369", "Title only", [], "2026-07-16"), baseline=True)
    return client


def test_the_form_keeps_what_was_chosen(site, lang) -> None:
    params = {"q": '"provisioning rules"', "jel": "G2", "year": "2026", "tier": "medium", "topic": "debt & <CREDIT>",
              "view": "scored", "sort": "relevance"}
    body = site.get("/", params=params).text
    form = html.unescape(re.search(r'<form class="search".*?</form>', body, re.S).group())
    assert 'name="q" value=""provisioning rules""' in form
    for chosen in ('value="2026" selected', 'value="medium" selected', 'value="Debt & <credit>" selected',
                   'name="view" value="scored"', 'name="sort" value="relevance"'):
        assert chosen in form
    assert f'href="/?sort=relevance">{lang("Clear", "清除")}</a>' in form
    assert re.search(lang(r"1 matching result\b", r"共 1 条匹配结果"), body)
    assert "Debt & <credit>" not in body and '<a href="/paper/1366">' in body


def test_the_search_button_comes_after_every_condition(site, lang) -> None:
    """只用键盘的人选完最后一个下拉框，再按一次 Tab 应该到「搜索」，不是「清除」或别的列表。"""
    body = site.get("/", params={"year": "2026", "view": "scored"}).text
    form = re.search(r'<form class="search".*?</form>', body, re.S).group()
    order = re.findall(r'<(?:input type="(?:search|text)" name="(\w+)"|select name="(\w+)"|(button) |a (class))', form)
    assert ["".join(found) for found in order] == ["q", "jel", "year", "tier", "topic", "button", "class"]
    current = re.findall(r'<a class="btn[^>]*aria-current=true>([^<]+)</a>', body)
    assert current == [lang("Abstract available 1", "已抓摘要 1")]
    assert lang("All 2", "全部 2") in body and "1369" in site.get("/", params={"year": "2026"}).text


def test_the_api_takes_the_same_filters(site) -> None:
    def series(**params):
        answer = site.get("/api/papers.json", params=params).json()
        assert answer["total"] == len(answer["items"])
        return [item["series"] for item in answer["items"]]

    assert series(q="rules provisioning") == series(jel="G2", year="2026", tier="medium") == series(view="scored") == ["1366"]
    assert series(tier="high") == [] and "1369" in series(sort="relevance")
    tiers = {item["series"]: item["tier"] for item in site.get("/api/papers.json").json()["items"]}
    assert tiers["1366"] == "medium" and tiers["1369"] is None, "没评过分不能写成 low"
    for bad in ({"year": "26"}, {"tier": "top"}, {"view": "x"}, {"sort": "x"}):
        assert site.get("/api/papers.json", params=bad).status_code == 422


def test_tags_on_the_paper_page_lead_to_similar_papers(client) -> None:  # noqa: F811
    with db.session() as store:
        store.execute("UPDATE papers SET jel_codes = '[\"G21 - Banks; Mortgages\"]', topics = '[\"Debt & credit\"]' WHERE series = '1366'")
    tags = re.findall(r'<a class="tag" href="([^"]+)">', client.get("/paper/1366").text)
    assert len(tags) == 2
    for link in tags:
        assert '<a href="/paper/1366">' in client.get(html.unescape(link)).text


def test_a_very_long_jel_label_still_works_as_a_link(client) -> None:  # noqa: F811
    label = "C32 - Time-Series Models; Dynamic Quantile Regressions; Dynamic Treatment Effect Models; Diffusion Processes; State Space Models"
    with db.session() as store:
        store.execute("UPDATE papers SET jel_codes = ? WHERE series = '1366'", (json.dumps([label]),))
    page = client.get("/paper/1366").text
    assert f">{label}</a>" in page
    link = html.unescape(re.search(r'<a class="tag" href="([^"]+)">', page).group(1))
    assert link == "/?jel=C32" and '<a href="/paper/1366">' in client.get(link).text
    assert search.jel_code("Mortgages") == "Mortgages"
