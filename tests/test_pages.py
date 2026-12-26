"""页面渲染测试。

模板错误在单元测试里很容易漏掉——改个变量名、少个 endif，本地不点进去就发现
不了，直到线上 500。这里把每个页面都渲染一遍并做结构校验。
"""
from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
import threading
import unicodedata
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app import config, db, i18n, main, summaries

REAL_FILES = sorted(
    (Path(__file__).resolve().parent.parent / "summaries").glob("work*.json")
)
from app.bis import PaperDetail, PaperStub


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from app import config

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "EXPORT_DIR", tmp_path / "archive")
    monkeypatch.setattr(config, "STRICT_DATA_DIR", False)
    monkeypatch.setattr(config, "RUN_ON_STARTUP", False)
    monkeypatch.setattr(config, "ADMIN_TOKEN", "test-token")

    conn = db.connect(tmp_path / "t.db")
    db.init(conn)
    summaries.init(conn)
    stub = PaperStub(
        path="/publ/work1366", series="1366",
        title="Assessing the effects of recent provisioning rules",
        authors=["F. Gamboa", "C. Sanchez-Quinto"], pub_date="2026-07-09",
    )
    db.insert_stub(conn, stub, baseline=False)
    db.update_detail(
        conn, "/publ/work1366",
        PaperDetail(
            focus="Focus text long enough.", contribution="Contribution text.",
            findings="Findings text.", abstract="Abstract text.",
            jel_codes=["G21 - Banks"], keywords=["credit risk"],
            pdf_pages=43, authors=["F. Gamboa"],
        ),
        relevance=37, relevance_why="JEL 命中 G2，主题词 credit",
    )
    summaries.upsert(conn, {
        "series": "1366",
        "title_zh": "期限差异化拨备新规的影响",
        "citation": "Gamboa, F. (2026). Assessing... BIS Working Papers No 1366.",
        "research_question": "研究问题正文。" * 12,
        "core_findings": ["结论一，足够长的一句话。", "结论二，同样够长。", "结论三，也够长。"],
        "method_and_data": "方法与数据正文。" * 12,
        "key_evidence": [
            {"anchor": "Table 3, Column 6", "number": "0.86115",
             "detail": "这条证据说明了什么，写得足够长以通过完整性校验。" * 2},
            {"anchor": "Table 8", "number": "-0.23403",
             "detail": "第二条证据的说明文字，同样足够长以通过校验。" * 2},
            {"anchor": "Table 9", "number": "-0.08885",
             "detail": "第三条证据的说明文字，同样足够长以通过校验。" * 2},
        ],
        "contribution": "创新与贡献正文。" * 12,
        "limitations": "局限性正文。" * 12,
        "implications": "实际意义正文。" * 12,
        "key_takeaway": "三到五句话的总括。",
        "thesis": {
            "theme": "银行监管与信贷风险",
            "data_sources": "数据来源说明，需要至少三十个字才能通过完整性校验。",
            "replicability": "在中国复现的可行性说明。",
            "related_series": ["1346", "1352"],
            "research_gaps": ["缺口一", "缺口二"],
        },
        "review": {"status": "passed", "rounds": 3,
                   "caveats": ["引用 Table 3 时请注意口径问题，这条注意事项足够长。"]},
        "generated_by": "Claude Opus 4.8 · 全文精读",
        "generated_at": "2026-07-19",
    })
    conn.commit()
    conn.close()

    from app.main import app

    with TestClient(app) as c:
        yield c


PAGES = ["/", "/thesis", "/paper/1366", "/runs", "/admin"]


@pytest.mark.parametrize("path", PAGES)
def test_page_renders(client, path: str) -> None:
    r = client.get(path)
    assert r.status_code == 200, f"{path} 渲染失败：{r.text[:300]}"
    assert len(r.text) > 500


@pytest.mark.parametrize("path", PAGES)
def test_no_unrendered_jinja(client, path: str) -> None:
    """页面上不该出现没渲染掉的模板语法。

    BibTeX 块要排除掉：`title = {{...}}` 的双花括号是 BibTeX 用来保护
    专有名词大小写的合法语法（没有它，plain.bst 会把 LCR 转成 Lcr），
    与 Jinja 的 {{ }} 只是长得像。
    """
    body = client.get(path).text
    body = re.sub(r'<pre id="bibtex-text".*?</pre>', "", body, flags=re.S)
    assert "{{" not in body and "{%" not in body, f"{path} 有未渲染的模板标记"


@pytest.mark.parametrize("path", PAGES)
def test_no_undefined_css_vars(client, path: str) -> None:
    """内联样式里引用的 CSS 变量必须在样式表里定义过。

    改名重构时最容易留下这种问题——页面不报错，只是颜色悄悄变成透明。
    """
    css = (Path(__file__).parent.parent / "app/static/style.css").read_text(
        encoding="utf-8"
    )
    defined = set(re.findall(r"(--[a-z0-9-]+)\s*:", css))
    used = set(re.findall(r"var\((--[a-z0-9-]+)", client.get(path).text))
    missing = used - defined
    assert not missing, f"{path} 用了未定义的变量：{missing}"


def test_paper_page_has_toc_and_copy(client) -> None:
    """详情页有 19,000 字，没目录就只能一路滚到底。"""
    body = client.get("/paper/1366").text
    assert 'class="toc"' in body
    for key in ("research_question", "key_evidence", "limitations"):
        assert f'href="#s-{key}"' in body, f"目录缺少 {key}"
        assert f'id="s-{key}"' in body, f"正文缺少 {key} 锚点"
    # 写论文最高频的动作是复制引用与摘录证据
    assert 'data-copy="#citation-text"' in body
    assert 'data-copy="#zh-body"' in body


def test_paper_page_shows_evidence_numbers(client) -> None:
    body = client.get("/paper/1366").text
    assert "0.86115" in body and "Table 3, Column 6" in body
    assert 'class="evidence-num"' in body


def test_caveats_come_before_body(client) -> None:
    """引用注意事项必须排在正文之前——这是使用者最该先看到的。"""
    body = client.get("/paper/1366").text
    assert body.index('id="caveats"') < body.index('id="s-research_question"')


def test_thesis_index_takeaway_is_visible_but_clamped(client, lang) -> None:
    """索引页的摘要要截断显示，但**必须看得见**。

    原先把 .clamp 套在 <details> 里，折叠状态下是 0 行而不是 2 行 ——
    整个索引页看不到任何摘要内容，等于白截断。takeaway 中位数 637 字，
    13 篇全展开又比文章还长，所以是「截断显示 + 读全文链接」。
    """
    body = client.get("/thesis").text
    assert "clamp" in body and "takeaway" in body

    # 摘要不能被包在 details 里
    for block in re.findall(r"<details.*?</details>", body, re.S):
        assert "takeaway" not in block, "摘要又被折叠进 details 了"

    # 每篇都要有可点进去读全文的入口
    assert body.count(lang(">Read notes</a>", ">读全文</a>")) >= 13


def test_a_note_without_a_theme_is_listed_under_a_heading_of_its_own(client, lang) -> None:
    with db.session() as conn:
        summaries.upsert(conn, {"series": "1366", "title_zh": "没写主题的一篇"})
    body = client.get("/thesis").text
    assert lang("Uncategorized", "未归类") in body and "没写主题的一篇" in body and "银行监管与信贷风险" in body


def test_mobile_table_labels_present(client, lang) -> None:
    """小屏幕下表头会被隐藏，每个单元格得自带标签才看得懂。"""
    body = client.get("/").text
    for label in lang(("Priority", "Number", "Title", "Authors"), ("优先级", "刊号", "标题", "作者")):
        assert f'data-label="{label}"' in body, f"表格单元格缺少 {label} 标签"


def test_nav_marks_current_page(client) -> None:
    assert 'aria-current="page"' in client.get("/").text
    assert 'aria-current="page"' in client.get("/thesis").text


def test_accessibility_basics(client, lang) -> None:
    body = client.get("/").text
    assert 'class="skip"' in body, "缺少跳到主内容的链接"
    assert 'id="main"' in body
    assert 'scope="col"' in body, "表头缺少 scope"
    assert lang('lang="en"', 'lang="zh-CN"') in body


def test_external_links_are_safe(client) -> None:
    """所有 target=_blank 都要带 rel=noopener。"""
    for path in PAGES:
        body = client.get(path).text
        for tag in re.findall(r"<a\b[^>]*target=['\"]_blank['\"][^>]*>", body):
            assert "noopener" in tag, f"{path} 有外链缺 rel=noopener：{tag[:90]}"


def test_paper_without_summary_still_renders(client) -> None:
    """没有中文总结的论文也要能正常打开。"""
    conn = db.connect()
    db.insert_stub(
        conn,
        PaperStub(path="/publ/work999", series="999", title="No summary paper",
                  authors=[], pub_date="2020-01-01"),
        baseline=True,
    )
    conn.commit()
    conn.close()

    r = client.get("/paper/999")
    assert r.status_code == 200
    assert 'class="toc"' not in r.text        # 没总结就不该有目录


def test_search_covers_chinese_summaries(client) -> None:
    """搜中文词必须能命中中文总结。

    修复前：/?q=拨备 返回 0 条，而 No 1366 整篇都在讲拨备——搜索只覆盖
    英文抓取字段，站点最贵的 13 篇内容反而搜不到。读者脑子里的词是中文。
    """
    body = client.get("/", params={"q": "期限差异化拨备"}).text
    assert "work1366" in body or "1366" in body
    assert "共 0 条" not in body


def test_search_still_covers_english(client) -> None:
    body = client.get("/", params={"q": "provisioning"}).text
    assert "1366" in body


def test_search_no_match_is_clean(client, lang) -> None:
    body = client.get("/", params={"q": "zzz-不存在的词-zzz"}).text
    assert lang("No matching papers", "没有匹配的论文") in body


def _papers_listed(body: str) -> list[str]:
    return re.findall(r'<td data-label="[^"]*">\s*<a href="/paper/(\d+)">', body)


def test_view_filters(client, lang) -> None:
    """1369 篇里绝大多数只有标题，翻页会落进空表，所以要能只看有内容的。"""
    with db.session() as conn:
        db.insert_stub(conn, PaperStub("/publ/work1400", "1400", "Title only"), baseline=True)
        db.insert_stub(conn, PaperStub("/publ/work1401", "1401", "With abstract"), baseline=True)
        db.update_detail(conn, "/publ/work1401", PaperDetail(abstract="A."), relevance=1, relevance_why="x")
    everything = set(_papers_listed(client.get("/").text))
    scored = set(_papers_listed(client.get("/", params={"view": "scored"}).text))
    noted = _papers_listed(client.get("/", params={"view": "zh"}).text)
    assert {"1400", "1401", "1366"} <= everything
    assert "1401" in scored and "1400" not in scored
    assert noted == ["1366"]
    assert lang("Chinese notes 1", "中文总结 1") in client.get("/").text        # 筛选条带数量


def test_sort_by_relevance(client) -> None:
    with db.session() as conn:
        for series, date, points in (("1400", "2026-12-01", 5), ("1401", "2026-11-01", 90)):
            db.insert_stub(conn, PaperStub(f"/publ/work{series}", series, "T", [], date), baseline=True)
            db.update_detail(conn, f"/publ/work{series}", PaperDetail(abstract="A."), relevance=points, relevance_why="x")
    assert _papers_listed(client.get("/").text)[:2] == ["1400", "1401"]
    assert _papers_listed(client.get("/", params={"sort": "relevance"}).text)[0] == "1401"


def test_filters_survive_pagination(client, lang) -> None:
    """翻页时不能把筛选和排序丢掉。"""
    with db.session() as conn:
        for number in range(1400, 1460):
            path = f"/publ/work{number}"
            db.insert_stub(conn, PaperStub(path, str(number), f"Credit cycles {number}", [], "2026-12-01"), baseline=True)
            db.update_detail(conn, path, PaperDetail(abstract="A.", jel_codes=["E52"]), relevance=1, relevance_why="x")
    params = {"q": "credit cycles", "jel": "E52", "view": "scored", "sort": "relevance", "page": 2}
    body = client.get("/", params=params).text
    pager = html.unescape(re.search(r'<nav class="pager".*?</nav>', body, re.S).group())
    links = re.findall(r'href="([^"]+)"', pager)
    assert lang("Page 2 of 3", "第 2 / 3 页") in body
    assert [parse_qs(urlsplit(link).query)["page"] for link in links] == [["1"], ["3"]]
    for link in links:
        query = parse_qs(urlsplit(link).query)
        assert {k: query[k][0] for k in ("q", "jel", "view", "sort")} == {k: v for k, v in params.items() if k != "page"}
        assert len(_papers_listed(client.get(link).text)) in (25, 10)


def test_unscored_and_provisional_papers_are_told_apart(client) -> None:
    with db.session() as conn:
        for series in ("1400", "1401"):
            db.insert_stub(conn, PaperStub(f"/publ/work{series}", series, "T", [], "2026-12-01"), baseline=False)
        db.update_score(conn, "/publ/work1401", 30, "Provisional")
    rows = {s: r for r in client.get("/").text.split("<tr>") if (s := next(iter(_papers_listed(r)), ""))}
    assert "Pending" in rows["1400"] and "Low 0" not in rows["1400"]
    assert "Medium 30?" in rows["1401"] and "full abstract is not available yet" in rows["1401"]


def test_paper_page_without_an_abstract_shows_what_is_known(client) -> None:
    excerpt = "We study exchange rate pass-through and find that it rises with inflation."
    with db.session() as conn:
        for series, baseline, teaser in (("1400", False, excerpt), ("1401", False, ""), ("1402", True, "")):
            db.insert_stub(conn, PaperStub(f"/publ/work{series}", series, "T", [], "2026-12-01", teaser=teaser), baseline=baseline)
            db.update_partial(conn, f"/publ/work{series}", PaperDetail(topics=["Exchange rates"]))
    shown = client.get("/paper/1400").text
    assert excerpt in shown and "shortened by BIS" in shown
    assert '<a class="tag" href="/?topic=Exchange%20rates">Exchange rates</a>' in shown
    waiting, baseline = client.get("/paper/1401").text, client.get("/paper/1402").text
    assert "No abstract is stored" in waiting and "The next check will try again." in waiting
    assert "No abstract is stored" in baseline and "try again" not in baseline, "基线论文不会自动补抓，不能这么承诺"


def test_mobile_toc_keeps_all_sections(client) -> None:
    """手机上目录不能把七个维度藏掉。

    曾经给所有维度链接加了 class="sub"，而 CSS 在 ≤900px 下
    .toc .sub{display:none} —— 结果手机上目录只剩四个外围条目，
    「关键证据」（摘系数的地方）从目录里彻底消失。
    """
    body = client.get("/paper/1366").text
    toc = body[body.index('class="toc"'):body.index("</aside>")]
    assert 'class="sub"' not in toc, "目录链接不该带会被移动端隐藏的 class"
    for key in ("research_question", "core_findings", "key_evidence",
                "method_and_data", "contribution", "limitations", "implications"):
        assert f'href="#s-{key}"' in toc, f"移动端目录缺少 {key}"

    css = (Path(__file__).parent.parent / "app/static/style.css").read_text(encoding="utf-8")
    assert ".toc .sub { display: none; }" not in css


# ---------------------------------------------------------------- 页码链接
def test_pdf_page_links(client) -> None:
    """「PDF 第 N 页」应变成能直接跳转的链接。"""
    from app.main import _link_pdf_pages

    out = _link_pdf_pages("见 PDF 第 19 页的表格", "https://x/w.pdf", 3, 40)
    assert 'href="https://x/w.pdf#page=19"' in out


def test_printed_page_links_apply_offset(client) -> None:
    """印刷页码必须加偏移。

    BIS 的 PDF 前面有封面和免责声明，印刷第 1 页通常落在 PDF 第 3-4 页。
    不加偏移会跳错几页，读者对不上内容，很可能误判成总结写错了。
    """
    from app.main import _link_pdf_pages

    out = _link_pdf_pages("见印刷第 16 页", "https://x/w.pdf", offset=3, valid_until=40)
    assert "#page=19" in out, "印刷第 16 页 + 偏移 3 应指向 PDF 第 19 页"

    out = _link_pdf_pages("见印刷页 p.16", "https://x/w.pdf", offset=3, valid_until=40)
    assert "#page=19" in out


def test_no_link_when_offset_unknown(client) -> None:
    """偏移未知时宁可不给链接，也不能给一个跳错地方的。"""
    from app.main import _link_pdf_pages

    out = _link_pdf_pages("见印刷第 16 页", "https://x/w.pdf", offset=0, valid_until=0)
    assert "<a" not in out


def test_no_link_beyond_valid_range(client) -> None:
    """附录常常重新从第 1 页编号，超出适用范围就不给链接。

    实测 work1354 正文偏移 +3、附录偏移 +47，只取众数会让附录页码跳错几十页。
    """
    from app.main import _link_pdf_pages

    out = _link_pdf_pages("见印刷第 50 页", "https://x/w.pdf", offset=3, valid_until=43)
    assert "<a" not in out


def test_page_links_appear_on_real_page(client) -> None:
    body = client.get("/paper/1366").text
    assert "pageref" in body or "印刷" not in body


def test_real_summaries_have_page_offsets(client) -> None:
    """仓库里的总结都应带偏移量，否则页码链接一个都生成不出来。"""
    import json

    root = Path(__file__).parent.parent / "summaries"
    for path in sorted(root.glob("work*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        assert "pdf_page_offset" in data, f"{path.stem} 缺 pdf_page_offset"
        assert data["pdf_page_offset"] >= 0


# ---------------------------------------------------------------- BibTeX
def test_bibtex_generated(client) -> None:
    body = client.get("/paper/1366").text
    assert "@techreport" in body
    assert "Bank for International Settlements" in body
    assert 'data-copy="#bibtex-text"' in body


def test_bibtex_fields(client) -> None:
    from app.main import _bibtex

    entry = _bibtex(
        {"series": "1366"},
        {
            "series": "1366", "title": "Assessing the effects",
            "authors": ["Fredy Gamboa", "Camilo Sanchez-Quinto"],
            "pub_date": "2026-07-09",
            "pdf_url": "https://www.bis.org/publ/work1366.pdf",
        },
    )
    assert entry.startswith("@techreport{bis1366gamboa,")
    assert "Fredy Gamboa and Camilo Sanchez-Quinto" in entry
    assert "number      = {1366}" in entry
    assert "year        = {2026}" in entry
    assert entry.rstrip().endswith("}")


def test_bibtex_survives_missing_authors(client) -> None:
    from app.main import _bibtex

    entry = _bibtex({}, {"series": "1", "title": "T", "pub_date": "2020-01-01"})
    assert "@techreport{bis1," in entry


# ---------------------------------------------------------------- 证据括注
def test_evidence_citation_button(client) -> None:
    """结构化系数要能一键复制成可直接粘进正文的括注。"""
    body = client.get("/paper/1366").text
    assert body.count('class="evidence-cite"') == len(re.findall(r'data-cite="[^"]+"', body)) > 0


def test_real_summaries_structured_coefficients() -> None:
    """coef 必须是能逐字回原文核验的数值，不能是中文转述或换算值。"""
    import json
    import re as _re

    root = Path(__file__).parent.parent / "summaries"
    bad = []
    for path in sorted(root.glob("work*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        for i, ev in enumerate(data.get("key_evidence", [])):
            coef = ev.get("coef")
            if coef is None:
                continue
            # 允许纯数字、带 %、以及原文里的英文/短划线区间
            if not _re.fullmatch(
                r"-?\d+(\.\d+)?%?(\s*(to|[–-])\s*-?\d+(\.\d+)?%?)?", str(coef)
            ):
                bad.append((path.stem, i, coef))
    assert not bad, f"coef 不是可核验的数值：{bad}"


def test_page_range_is_linked_whole(client) -> None:
    """页码区间要整体成为链接，不能截成「印刷第1」后面挂着「–2页」。"""
    from app.main import _link_pdf_pages

    out = _link_pdf_pages("原文（印刷第1–2页）", "https://x/w.pdf", 3, 40)
    assert ">印刷第1–2页</a>" in out, out
    assert "#page=4" in out          # 区间取起始页

    out = _link_pdf_pages("见 PDF 第 19-20 页", "https://x/w.pdf", 3, 40)
    assert ">PDF 第 19-20 页</a>" in out
    assert "#page=19" in out


def test_review_note_is_visible_not_only_tooltip(client, lang) -> None:
    """质检状态说明不能只放在 title 属性里——手机上没有 hover。

    这条决定读者敢不敢引用一篇总结，藏在 tooltip 里等于没有。
    """
    conn = db.connect()
    summaries.upsert(conn, {
        "series": "1366", "title_zh": "有问题的一篇",
        "thesis": {"theme": "银行监管与信贷风险"},
        "key_takeaway": "摘要。",
        "review": {"status": "issues"},
    })
    conn.commit()
    conn.close()

    body = client.get("/thesis").text
    assert lang("Review issues", "质检未通过") in body
    # 说明文字必须作为正文出现，而不是只在 title="..." 里
    stripped = re.sub(r'title="[^"]*"', "", body)
    assert lang("check the original before citing", "引用前请自行核对原文") in stripped


def test_back_link_degrades_without_js(client) -> None:
    """返回链接在没有 JS 时也要能用，所以 href 必须是真地址。"""
    body = client.get("/paper/1366").text
    assert 'href="/" data-back' in body


# ---------------------------------------------------------------- BibTeX 正确性
class TestBibtexAuthors:
    """作者顺序必须来自 APA 引用，不能用 BIS 接口返回的顺序。

    终检发现 13 篇里有 10 篇的 BibTeX 首作者与 PDF 封面署名不符：
    work1364 接口给 Zampolli 打头，封面是 Gorea。复核 agent 实际编译了
    LaTeX，证实正文会印成「Zampolli et al. (2026)」——参考文献表也跟着错，
    答辩时一翻原文封面当场对不上。
    """

    def test_order_follows_citation_not_api(self) -> None:
        from app.main import _bibtex

        entry = _bibtex(
            {"citation": "Gorea, D., Ng, D. X., & Zampolli, F. (2026). T. BIS Working Papers No 1364."},
            # 接口返回的顺序是错的，必须被忽略
            {"series": "1364", "title": "T", "pub_date": "2026-06-28",
             "authors": ["Fabrizio Zampolli", "Denis Gorea", "Ding Xuan Ng"]},
        )
        assert entry.startswith("@techreport{bis1364gorea,")
        assert "{Gorea, D. and Ng, D. X. and Zampolli, F.}" in entry
        assert "zampolli," not in entry.splitlines()[0]

    def test_compound_surname_kept_whole(self) -> None:
        """"Di Stefano" 不能被截成 "Stefano"。"""
        from app.main import _authors_from_citation, _bibtex

        assert _authors_from_citation(
            "Di Stefano, A., Lengwiler, Y., & Rishabh, K. (2026)."
        ) == ["Di Stefano, A.", "Lengwiler, Y.", "Rishabh, K."]
        entry = _bibtex(
            {"citation": "Di Stefano, A., Lengwiler, Y. (2026)."},
            {"series": "1356", "title": "T", "pub_date": "2026-06-05"},
        )
        assert entry.startswith("@techreport{bis1356distefano,")

    def test_diacritics_folded_not_dropped(self) -> None:
        """Hördahl 的 key 应是 hordahl，不是 hrdahl。"""
        from app.main import _bibtex

        entry = _bibtex(
            {"citation": "Hördahl, P., Kısacıkoğlu, B. (2026)."},
            {"series": "1361", "title": "T", "pub_date": "2026-06-16"},
        )
        assert entry.startswith("@techreport{bis1361hordahl,")
        assert "Hördahl, P. and Kısacıkoğlu, B." in entry

    def test_falls_back_to_api_authors_without_citation(self) -> None:
        from app.main import _bibtex

        entry = _bibtex({}, {"series": "1", "title": "T",
                             "pub_date": "2020-01-01", "authors": ["Jane Roe"]})
        assert "@techreport{bis1roe," in entry
        assert "{Jane Roe}" in entry


class TestBibtexSyntax:
    """条目必须能真的编译。"""

    def test_latex_reserved_chars_escaped(self) -> None:
        from app.main import _bibtex

        entry = _bibtex(
            {}, {"series": "9", "title": "Cost & risk: 50% of #1 funding",
                 "pub_date": "2026-01-01", "authors": ["A B"]},
        )
        assert r"\&" in entry and r"\%" in entry and r"\#" in entry
        # 转义后不应再有裸的保留字符（url 行除外）
        for line in entry.splitlines():
            if "url" in line:
                continue
            for ch in ("&", "%", "#"):
                for i, c in enumerate(line):
                    if c == ch:
                        assert line[i - 1] == "\\", f"{ch} 未转义: {line}"

    def test_html_entities_decoded(self) -> None:
        """Ger&#353;l 里的 & 和 # 都是 LaTeX 保留字符，不解码就编译不过。"""
        from app.main import _bibtex

        entry = _bibtex(
            {}, {"series": "9", "title": "T", "pub_date": "2026-01-01",
                 "authors": ["Adam Ger&#353;l"]},
        )
        assert "Geršl" in entry
        assert "&#" not in entry

    def test_month_is_macro_not_braced(self) -> None:
        """month = jul（宏），不是 month = {jul}（字面量）。"""
        from app.main import _bibtex

        entry = _bibtex({}, {"series": "9", "title": "T", "pub_date": "2026-07-09"})
        assert "month       = jul" in entry
        assert "{jul}" not in entry

    def test_title_case_protected(self) -> None:
        from app.main import _bibtex

        entry = _bibtex({}, {"series": "9", "title": "LCR and NBFI risk",
                             "pub_date": "2026-01-01"})
        assert "title       = {{LCR and NBFI risk}}" in entry

    def test_braces_balanced(self) -> None:
        from app.main import _bibtex

        entry = _bibtex(
            {"citation": "Di Stefano, A. (2026)."},
            {"series": "9", "title": "A & B", "pub_date": "2026-01-01"},
        )
        assert entry.count("{") == entry.count("}")


@pytest.mark.skipif(not REAL_FILES, reason="尚未生成中文总结")
@pytest.mark.parametrize("path", REAL_FILES, ids=lambda p: p.stem)
def test_real_bibtex_first_author_matches_citation(path: Path) -> None:
    """仓库里每一篇的 BibTeX 首作者都要与 APA 引用一致。"""
    import json as _json

    from app.main import _authors_from_citation, _bibtex

    data = _json.loads(path.read_text(encoding="utf-8"))
    parsed = _authors_from_citation(data["citation"])
    assert parsed, f"{path.stem} 的 citation 解析不出作者"
    listed = data["citation"].split(" (")[0].replace("& ", "")
    assert ", ".join(parsed) == listed, f"{path.stem} 的作者没有全部读出来"

    title = summaries._CITED_TITLE.search(data["citation"]).group(1)
    assert f"{title}. BIS" in data["citation"] or f"{title}? BIS" in data["citation"]
    entry = _bibtex(data, {"series": data["series"], "title": title,
                           "pub_date": "2026-01-01"})
    surname = parsed[0].split(",")[0]
    folded = unicodedata.normalize("NFKD", surname)
    expect = re.sub(r"[^A-Za-z]", "", folded).lower()
    assert entry.startswith(f"@techreport{{bis{data['series']}{expect},")


class TestErrorPages:
    """浏览器里的错误不该是一段裸 JSON。

    终检：整个应用没注册 exception_handler，页面路由上的 404/422 一律
    以 JSON 返回，浏览器里是个没有导航、没有返回入口的死胡同。
    API 路径仍应保持 JSON。
    """

    def test_html_404_is_a_page(self, client, lang) -> None:
        r = client.get("/paper/9999")
        assert r.status_code == 404
        assert "text/html" in r.headers["content-type"]
        assert lang("Back to papers", "回论文库") in r.text
        assert "<nav" in r.text          # 有导航，不是死胡同

    def test_only_a_missing_paper_is_blamed_on_its_number(self, client, lang) -> None:
        hint = lang("The paper number may be wrong", "刊号写错了")
        assert hint in client.get("/paper/9999").text
        unknown, format_ = client.get("/nosuch"), client.get("/digest/latest.docx")
        assert unknown.status_code == format_.status_code == 404
        assert hint not in unknown.text + format_.text and "Not Found" not in unknown.text
        assert "md, html, txt" in format_.text

    def test_html_422_is_a_page(self, client, lang) -> None:
        r = client.get("/", params={"q": "x" * 400})
        assert r.status_code == 422
        assert "text/html" in r.headers["content-type"]
        assert lang("Back to papers", "回论文库") in r.text

    def test_page_title_length_is_searchable(self, client) -> None:
        """站点自己展示的最长标题，必须能整段贴进搜索框。

        原先 q 限 120 字符、jel 限 20，而页面上展示的标题最长 160、
        JEL 标签最长 85 —— 把看到的内容复制进搜索框必定撞 422。
        """
        long_title = "Assessing the effects of recent provisioning rules on " * 3
        assert len(long_title) > 120
        assert client.get("/", params={"q": long_title}).status_code == 200

        long_jel = "G21 - Banks; Depository Institutions; Micro Finance Institutions; Mortgages"
        assert len(long_jel) > 20
        assert client.get("/", params={"jel": long_jel}).status_code == 200

    def test_api_404_stays_json(self, client) -> None:
        r = client.get("/thesis/9999.md")
        assert r.status_code == 404
        assert "application/json" in r.headers["content-type"]

    def test_api_422_stays_json(self, client) -> None:
        r = client.get("/api/papers.json", params={"limit": 99999})
        assert r.status_code == 422
        assert "application/json" in r.headers["content-type"]

    def test_admin_errors_stay_json(self, client) -> None:
        r = client.post("/admin/run")
        assert r.status_code in (401, 503)
        assert "application/json" in r.headers["content-type"]


def test_api_offset_upper_bound(client) -> None:
    """offset 只限下界不限上界时，超大值会让 sqlite3 抛 OverflowError -> 500。"""
    r = client.get("/api/papers.json", params={"offset": 2**63})
    assert r.status_code == 422, "应被参数校验挡下，而不是 500"


def test_search_normalises_invisible_whitespace(client, lang) -> None:
    """从 PDF 复制来的词常带不可见空白，不规范化就静默搜不到。

    这类失败最难察觉：不报错，只是结果数悄悄变成 0 或变少。
    """
    plain = client.get("/", params={"q": "拨备"})
    for weird in [" 拨备 ", "拨​备", "　拨备　", "  拨备  "]:
        r = client.get("/", params={"q": weird})
        assert r.status_code == 200
        pattern = lang(r"(\d+) matching results?\b", r"共 (\d+) 条")
        n_plain = re.search(pattern, plain.text)
        n_weird = re.search(pattern, r.text)
        assert n_plain and n_weird and n_plain.group(1) == n_weird.group(1), (
            f"{weird!r} 的结果数与干净词不一致"
        )


def test_admin_archive_uses_header_not_query_token(client):
    assert client.get('/admin/export.zip?token=test-token').status_code == 401
    response = client.get('/admin/export.zip', headers={'X-Admin-Token': 'test-token'})
    assert response.status_code == 200
    html = client.get('/admin').text
    assert "'X-Admin-Token': token()" in html
    assert '?token=' not in html


def test_public_runs_hide_recipient_and_error_details(client, monkeypatch, lang):
    from app import config
    monkeypatch.setattr(config, 'MAIL_TO', ['private-recipient@example.com'])
    conn = db.connect()
    conn.execute("INSERT INTO runs (trigger, started_at, status, error) VALUES (?, ?, ?, ?)",
                 ('test', '2026-01-01', 'error', 'private-recipient@example.com'))
    conn.commit()
    conn.close()
    body = client.get('/runs').text
    assert 'private-recipient@example.com' not in body
    assert lang('An error occurred; check private server logs.', '运行出错，详情见服务器日志。') in body


def test_admin_refresh_pdf_links_endpoint(client, monkeypatch) -> None:
    from app import pipeline

    monkeypatch.setattr(
        pipeline, "refresh_pdf_links",
        lambda conn, limit, interrupted: {"refreshed": limit, "failed": 0, "remaining": 0},
    )
    assert client.post("/admin/refresh-pdf-links").status_code == 401
    headers = {"X-Admin-Token": "test-token"}
    r = client.post("/admin/refresh-pdf-links?limit=7", headers=headers)
    assert r.status_code == 200
    assert r.json() == {"refreshed": 7, "failed": 0, "remaining": 0}
    assert client.post("/admin/refresh-pdf-links?limit=501", headers=headers).status_code == 422
    assert "/admin/refresh-pdf-links" in client.get("/admin").text


def test_the_workflow_link_needs_the_token(client, monkeypatch) -> None:
    """部署用的仓库可能是私有的，它的名字不能写在谁都能打开的 /admin 页面上。"""
    from app import config

    monkeypatch.setattr(config, "GITHUB_REPO", "someone/private-copy")
    monkeypatch.setattr(config, "EXTERNAL_MAILER", True)
    assert "private-copy" not in client.get("/admin").text
    assert client.get("/admin/workflow").status_code == 401
    answer = client.get("/admin/workflow", headers={"X-Admin-Token": "test-token"}).json()
    assert answer == {"url": f"https://github.com/someone/private-copy/actions/workflows/{config.WORKFLOW_FILE}"}
    monkeypatch.setattr(config, "GITHUB_REPO", "")
    assert client.get("/admin/workflow", headers={"X-Admin-Token": "test-token"}).json() == {"url": ""}


@pytest.mark.parametrize("path, status", [
    ("/", 200), ("/static/style.css", 200), ("/feed.atom", 200), ("/paper/9999", 404), ("/admin/run", 405),
])
def test_every_answer_carries_the_security_headers(client, path: str, status: int) -> None:
    answer = client.get(path)
    assert answer.status_code == status
    assert answer.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'self'" in answer.headers["content-security-policy"], "别的网站不能把管理台嵌进框里"


@pytest.mark.parametrize("path", ["/admin/backfill", "/admin/refresh-pdf-links"])
def test_only_one_job_reads_from_bis(client, monkeypatch, path) -> None:
    from app import pipeline, scheduler

    for name in ("backfill_details", "refresh_pdf_links"):
        monkeypatch.setattr(pipeline, name, lambda conn, limit, interrupted: {})
    call = lambda: client.post(path, headers={"X-Admin-Token": "test-token"}).status_code
    monkeypatch.setattr(scheduler, "_running", threading.Event())
    with scheduler.upkeep() as interrupted:
        assert call() == 409, "另一件补抓还没做完"
        assert not interrupted()
        scheduler._running.set()
        assert interrupted(), "每周检查开始了，补抓要让路"
    assert call() == 409, "检查在跑"
    scheduler._running.clear()
    assert call() == 200 and call() == 200, "做完要放开锁"


def test_paper_without_bis_links_shows_a_note_instead_of_empty_buttons(client, lang) -> None:
    """WP1323：BIS 新站不再列出，旧地址会跳到 WP1242，链接被清空后不能留下 href="" 的按钮。"""
    conn = db.connect()
    db.insert_stub(conn, PaperStub("/publ/work1323", "1323", "Banks and capital requirements"),
                   baseline=True)
    db.clear_links(conn, "/publ/work1323")
    conn.commit()
    conn.close()
    body = client.get("/paper/1323").text
    assert lang("BIS no longer lists a page for this paper", "BIS 新站上已找不到这篇论文的页面") in body
    assert lang("BIS abstract ↗", "BIS 摘要页") not in body and lang("Full PDF", "PDF 全文") not in body
    assert 'href=""' not in body


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
@pytest.mark.parametrize("path", ["/", "/paper/1366", "/thesis", "/runs", "/ranking", "/admin", "/paper/9999"])
def test_the_scripts_of_a_page_work_together(client, path) -> None:
    """一页里几段脚本共用全局名字：有一个名字声明两次，后一段就整段不执行，页面上却什么都看不出来。"""
    scripts = re.findall(r"<script>(.*?)</script>", client.get(path).text, re.S)
    assert len(scripts) >= 2
    check = "const vm = require('vm'); const context = vm.createContext({});" \
            "for (const code of JSON.parse(require('fs').readFileSync(0, 'utf8'))) {" \
            "  try { new vm.Script(code).runInContext(context) }" \
            "  catch (error) { if (error instanceof SyntaxError || error.name === 'SyntaxError') { console.log(error.message); process.exit(1) } } }"
    done = subprocess.run(["node", "-e", check], input=json.dumps(scripts), capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stdout + done.stderr


def test_pages_do_not_rely_on_global_functions(client) -> None:
    """脚本都包在函数里，写在标签上的 onclick 就找不到它们了。"""
    for path in ("/", "/paper/1366", "/thesis", "/runs", "/ranking", "/admin"):
        assert not re.search(r"<[^>]+\son(click|submit|change)=", client.get(path).text), path


def _palettes() -> dict[str, dict[str, str]]:
    css = (Path(__file__).resolve().parent.parent / "app/static/style.css").read_text(encoding="utf-8")
    blocks = {
        "light": r"\n:root \{(.*?)\n\}", "light, chosen": r':root\[data-theme="light"\] \{(.*?)\n\}',
        "dark": r"prefers-color-scheme: dark\) \{\s+:root \{(.*?)\n  \}", "dark, chosen": r':root\[data-theme="dark"\] \{(.*?)\n\}',
    }
    colors = {name: dict(re.findall(r"--([\w-]+):\s*(#[0-9a-f]{3,6})\b", re.search(block, css, re.S).group(1))) for name, block in blocks.items()}
    return {name: {key: "#" + "".join(c * 2 for c in value[1:]) if len(value) == 4 else value for key, value in found.items()}
            for name, found in colors.items()}


def _contrast(first: str, second: str) -> float:
    def luminance(color: str) -> float:
        parts = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        red, green, blue = (part / 12.92 if part <= 0.03928 else ((part + 0.055) / 1.055) ** 2.4 for part in parts)
        return 0.2126 * red + 0.7152 * green + 0.0722 * blue

    high, low = sorted((luminance(first), luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def test_colors_are_readable_by_day_and_by_night() -> None:
    palettes = _palettes()
    assert palettes["light"] == palettes["light, chosen"] and palettes["dark"] == palettes["dark, chosen"], "手动切换和跟随系统要一样"
    for name, colors in palettes.items():
        for text in ("ink", "ink-2", "muted", "accent", "ok", "danger-ink"):
            for background in ("bg", "surface", "surface-2"):
                assert _contrast(colors[text], colors[background]) >= 4.5, f"{name}: {text} on {background}"
        for kind in ("accent", "warn", "danger"):
            assert _contrast(colors[f"{kind}-ink"], colors[f"{kind}-soft"]) >= 4.5, f"{name}: {kind}"


def test_run_history_shows_only_what_applies(client, monkeypatch, lang) -> None:
    from app import config

    with db.session() as store:
        db.finish_run(store, db.start_run(store, "schedule"), status="ok")
    body = client.get("/runs").text
    schedule = lang("Schedule", "调度")
    assert f"{schedule} <b>" in body
    assert lang(
        "If a recipient was refused, or the mail server took the digest but did not confirm it, the papers still count as reported and the home page keeps saying so.",
        "有人被拒收、或服务器收下了信却没有确认时，论文仍算已报告，首页会一直提示。",
    ) in body
    assert re.search(r'<td data-label="[^"]+" class="muted"></td>', body), "空备注在手机上要能收起"
    monkeypatch.setattr(config, "EXTERNAL_MAILER", True)
    body = client.get("/runs").text
    assert f"{schedule} <b>" not in body, "进程内的定时器关着，不该显示它的时间"
    assert lang("Set by GitHub Actions", "由 GitHub Actions 安排") in body
    assert lang(
        "The external mailer marks the papers as reported only after it confirms the digest.",
        "外部代发确认之后，才把这些论文标成已报告。",
    ) in body


def _outside(body: str, code: str) -> str:
    """The visible text that is not inside an element with this lang attribute."""
    class Reader(HTMLParser):
        open: list[tuple[str, bool]] = []
        text = ""

        def handle_starttag(self, tag, attrs) -> None:
            if tag not in ("br", "img", "input", "meta", "link", "hr"):
                inside = bool(self.open) and self.open[-1][1]
                self.open = [*self.open, (tag, inside or tag in ("script", "style", "title") or (dict(attrs).get("lang") == code and tag != "html"))]

        def handle_endtag(self, tag) -> None:
            while self.open and self.open[-1][0] != tag:
                self.open = self.open[:-1]
            self.open = self.open[:-1]

        def handle_data(self, data) -> None:
            if not (self.open and self.open[-1][1]):
                self.text += data

    reader = Reader()
    reader.feed(body)
    return reader.text


@pytest.mark.parametrize("path", ["/", "/paper/1366", "/thesis"])
def test_each_text_names_its_language(client, monkeypatch, path) -> None:
    """读屏软件按 lang 选嗓音：中文笔记标成英文，念出来是一串乱码。"""
    monkeypatch.setattr(config, "SITE_TITLE", "BIS")            # 站名用什么语言由部署的人定，两版的默认值不同
    monkeypatch.setattr(i18n, "LANG", "en")
    # 除外的是英文句子里的主题名，和测试数据里的打分说明
    left = _outside(re.sub('<span class="dir">.*?</span>', "", client.get(path).text), "zh-CN")
    assert re.findall("[\u4e00-\u9fff]{2,}", re.sub("命中|主题词", "", left)) == []
    monkeypatch.setattr(i18n, "LANG", "zh")
    left = _outside(client.get(path).text, "en")
    assert not [text for text in ("Assessing the effects", "Focus text", "Abstract text") if text in left]


def test_an_old_link_to_a_page_that_is_gone_shows_the_last_page(client, monkeypatch) -> None:
    monkeypatch.setattr(main, "PAGE_SIZE", 2)
    with db.session(config.DB_PATH) as conn:
        for number in ("1400", "1401"):
            db.insert_stub(conn, PaperStub(f"/publ/work{number}", number, "Credit cycles"), baseline=True)
    body = client.get("/?page=9").text
    assert _papers_listed(body) == _papers_listed(client.get("/?page=2").text) and len(_papers_listed(body)) == 1
    assert "2 / 2" in body and "9 / 2" not in body
    found = client.get("/?q=credit&page=9").text
    assert len(_papers_listed(found)) == 1 and "No matching papers" not in found


def test_filters_say_how_many_papers_they_can_know(client) -> None:
    """JEL、主题、优先级要读过论文页才有。首次部署只读最新 60 篇，按 E5 筛选只有几篇，会让人以为 BIS 就写了这些。"""
    note = "known only for papers whose page was read"
    assert note not in client.get("/?jel=G2").text, "全都读过了，不必说"
    with db.session(config.DB_PATH) as conn:
        db.insert_stub(conn, PaperStub("/publ/work7", "7", "Credit cycles"), baseline=True)
    for query in ("jel=G2", "tier=low", "topic=Banking"):
        assert f"{note}: 1 of 2." in client.get(f"/?{query}").text, query
    assert note not in client.get("/?q=credit").text and note not in client.get("/").text


@pytest.mark.parametrize("status, style", [("ok", "ok"), ("running", "muted"), ("error", "bad"), ("interrupted", "bad")])
def test_the_state_of_a_check_is_shown_in_the_language_of_the_page(client, lang, status, style) -> None:
    with db.session(config.DB_PATH) as conn:
        conn.execute("INSERT INTO runs (trigger, started_at, status) VALUES ('startup-catchup', '2026-12-21T01:00:00+00:00', ?)", (status,))
    word = {"ok": "成功", "running": "进行中", "error": "失败", "interrupted": "被中断"}[status]
    body = client.get("/runs").text
    assert f'<b class="{style}">{lang(status, word)}</b>' in body and lang("startup-catchup", "启动后补查") in body


def test_notes_on_another_paper_are_marked(client, lang) -> None:
    """笔记按刊号对应论文。BIS 改了刊号之后，它会出现在别的论文名下，引用里的作者也是别人的。"""
    pages = ("/paper/1366", "/thesis", "/thesis/1366.md", "/thesis.md")
    cited = "Assessing the effects of recent provisioning rules on consumer credit allocation in Colombia"
    warning = lang(f"These notes were written about another paper: {cited}.", f"这份笔记写的是另一篇论文：{cited}。")
    for title in ("Assessing the effects of recent provisioning rules", cited, "Assessing effects of the recent provisioning rules on credit allocation in Colombia"):
        with db.session(config.DB_PATH) as conn:
            conn.execute("UPDATE papers SET title = ?", (title,))
        assert not [page for page in pages if warning in client.get(page).text], "少了副标题，或者改了几个字，还是这一篇"
    assert "Gamboa-Estrada, F." in (own := client.get("/paper/1366").text)[own.index('id="bibtex-text"'):]
    with db.session(config.DB_PATH) as conn:
        conn.execute("""UPDATE papers SET title = 'Gold and the dollar', authors = '["N. New"]'""")
    assert [page for page in pages if warning in client.get(page).text] == list(pages)
    entry = (other := client.get("/paper/1366").text)[other.index('id="bibtex-text"'):][:400]
    assert "N. New" in entry and "Gamboa" not in entry


def test_the_way_back_leads_to_the_list_one_came_from(client) -> None:
    """用无头浏览器验证过行为；这里只防整段脚本被误删。"""
    body = client.get("/paper/1366").text
    assert re.search(r'<a href="/" data-back>', body) and "querySelectorAll('a[data-back]')" in body and "sessionStorage.setItem('papers'" in body


def test_dark_colors_are_not_printed() -> None:
    """勾了“背景图形”再打印时，深色主题会印成黑底黑字。"""
    css = (Path(main.__file__).parent / "static/style.css").read_text(encoding="utf-8")
    for match in re.finditer(r'prefers-color-scheme: dark|data-theme="dark"', css):
        before = css[:match.start()]
        assert "@media screen" in before[before.rfind("\n@media"):], css[match.start() - 60:match.end()]


def test_initials_joined_by_a_hyphen_are_kept_together() -> None:
    names = main._authors_from_citation("Banerjee, R., Gutiérrez, J. E., Şahin, Ç., & Serena, J.-M. (2026). Credit supply. BIS Working Papers No 1360.")
    assert names == ["Banerjee, R.", "Gutiérrez, J. E.", "Şahin, Ç.", "Serena, J.-M."]
