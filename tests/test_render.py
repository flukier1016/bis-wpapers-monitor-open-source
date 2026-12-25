"""评分与渲染测试。"""
from __future__ import annotations

import re

from app import ranking, render, scoring
from app.bis import PaperDetail

FIXED_INCOME = PaperDetail(
    focus="f", contribution="c", findings="fi",
    abstract="We study the yield curve and term premium in sovereign bond markets.",
    jel_codes=["E43 - Interest Rates", "F31 - Foreign Exchange", "H63 - Sovereign Debt"],
    keywords=["yield curve", "term premium", "bond"],
    pdf_pages=32,
)
OFF_TOPIC = PaperDetail(
    focus="f", contribution="c", findings="fi",
    abstract="We study medieval agricultural land tenure patterns.",
    jel_codes=["N53 - Economic History"], keywords=["land tenure"], pdf_pages=110,
)


def test_relevant_paper_outranks_off_topic() -> None:
    hot = scoring.score_paper("Yield curve dynamics and FX carry", FIXED_INCOME)
    cold = scoring.score_paper("Medieval land tenure", OFF_TOPIC)
    assert hot.total > cold.total
    assert scoring.tier(hot.total) == "high"
    assert scoring.tier(cold.total) == "low"


def test_score_explains_itself(lang) -> None:
    score = scoring.score_paper("Yield curve dynamics", FIXED_INCOME)
    assert lang("JEL matches", "JEL 命中") in score.why
    assert lang("Topics", "主题词") in score.why
    assert score.total > 0


def test_off_topic_gets_honest_reason(lang) -> None:
    score = scoring.score_paper("Medieval land tenure", OFF_TOPIC)
    assert lang("Little overlap with fixed income", "与固收、外汇和货币政策关联较弱") in score.why
    assert lang("Long", "篇幅偏长") in score.why


def test_same_jel_family_not_double_counted() -> None:
    """E43/E44 同属 E4 大类，只应按最高分计一次。"""
    many = PaperDetail(jel_codes=["E43 - x", "E44 - y"], pdf_pages=30)
    one = PaperDetail(jel_codes=["E43 - x"], pdf_pages=30)
    assert scoring.score_paper("t", many).total == scoring.score_paper("t", one).total


def test_jel_points_are_capped() -> None:
    """JEL 堆料不应无限加分，否则会压过主题相关性。"""
    stuffed = PaperDetail(
        jel_codes=["E43 - a", "E52 - b", "F31 - c", "G12 - d", "H63 - e", "G01 - f"],
        pdf_pages=50,
    )
    score, rules = scoring.score_paper("t", stuffed), ranking.current()
    assert score.total == rules.jel_max_points == 30
    assert len(score.why.split("/")) == rules.jel_max_groups == 3


def test_score_never_negative() -> None:
    assert scoring.score_paper("", PaperDetail(pdf_pages=500)).total >= 0


# ---------------------------------------------------------------- 渲染
PAPER = {
    "series": "1369", "title": "The evolving nexus: sovereigns, banks & NBFIs",
    "authors": ["Stefan Avdjiev", "Bryan Hardy"], "pub_date": "2026-07-16",
    "abstract_url": "https://www.bis.org/publ/work1369.htm",
    "pdf_url": "https://www.bis.org/publ/work1369.pdf",
    "pdf_pages": 37, "pdf_size_kb": 687,
    "jel_codes": ["F34 - International Lending"], "keywords": ["nexus", "banks"],
    "focus": "Focus paragraph.", "contribution": "Contribution paragraph.",
    "findings": "Findings paragraph.", "abstract": "Abstract paragraph.",
    "relevance": 55, "relevance_why": "JEL matches F3",
}


def test_markdown_contains_all_required_fields(lang) -> None:
    md = render.to_markdown([PAPER])
    for needle in (
        "The evolving nexus", "Stefan Avdjiev, Bryan Hardy", "2026-07-16",
        "work1369.htm", "work1369.pdf", lang("Focus", "研究问题"), lang("Findings", "核心结论"),
        lang("Contribution", "创新与贡献"), lang("Abstract", "摘要"), "Key Takeaway",
    ):
        assert needle in md, f"简报缺少 {needle}"


def test_markdown_labels_provenance(lang) -> None:
    """需求 7：必须能分清哪些是作者原文、哪些是系统计算。"""
    md = render.to_markdown([PAPER])
    assert lang("BIS original: Focus", "BIS 官方 Focus 原文") in md
    assert lang("BIS original: Findings", "BIS 官方 Findings 原文") in md
    assert lang("not the authors", "非作者观点") in md
    assert lang("not generated", "不做推测性补充") in md


def test_markdown_has_no_accidental_html_tags(lang) -> None:
    """`<BIS original: Focus>` 恰好是合法的 HTML 标签写法，渲染后来源标注会整段消失。"""
    md = render.to_markdown([PAPER, {**PAPER, "series": "1368"}])
    tags = [t for t in re.findall(r"<([^>\n]+)>", md) if not t.startswith("https://")]
    assert not tags, tags


def test_text_from_the_website_stays_text_in_markdown() -> None:
    """标题和摘要里的标签、链接、图片，在读者的 Markdown 软件里不能变成真的。"""
    trap = 'A <img src=x onerror=a()> ![b](https://evil.example/b.png) [c][d] | \\<i> e'
    papers = [{**PAPER, "title": trap, "authors": [trap], "abstract": trap, "findings": trap}, {**PAPER, "series": "1368"}]
    md = render.to_markdown(papers)
    assert md.count("onerror") == 7                     # 表格两格，下面标题、作者、两段正文和要点各一处
    assert md.count(r"\<img src=x") == 7 and md.count(r"\](https://evil.example") == 7
    assert md.count(r"c\][d") == 6 and md.count(r"c\]\[d\]") == 1, "作链接文字的那一处，方括号都要转义"
    assert md.count("\\\\\\<i>") == 7
    assert md.count(r"\| ") == 2, "竖线只在表格里要紧"
    plain = "If x < 3 and y<2, [0, 1] is C:\\temp and not a_b, AT&T & Co. grew by ~5% in 2008. 1) #1"
    assert plain in render.to_markdown([{**PAPER, "abstract": plain}]), "平常的写法原样保留"
    for text, written in {
        "```": r"\`\`\`", "# A": r"\# A", "#1 of 5": "#1 of 5", "> 5%": r"\> 5%", ">5%": r"\>5%", "- 5": r"\- 5", "-5%": "-5%", "---": r"\---", "+ x": r"\+ x",
        "2008. A year": r"2008\. A year", "1) x": r"1\) x", "1.5% of": "1.5% of", "SOE*Post*Treat": r"SOE\*Post\*Treat", "by r*: safe": r"by r\*: safe",
        "_a_ x_i": r"\_a\_ x_i", "~~a~~": r"\~~a\~~", "&lt; &#60; R&D": r"\&lt; \&#60; R&D",
        "a\\": "a\\\\", r"\alpha": r"\alpha"}.items():
        assert f"\n\n{written}\n\n" in render.to_markdown([{**PAPER, "abstract": text}]), text
    note = render.summary_to_markdown({"series": "982", "title_zh": "r*"}, {**PAPER, "title": "Navigating by r*"})
    assert r"*Navigating by r\**" in note
    for title, written in {"Costs [draft]": r"Costs \[draft\]", "a|b": r"a\|b", r"\[|\] \beta": r"\\\[\|\\\] \beta", "a\\": "a\\\\"}.items():
        row = render.to_markdown([{**PAPER, "title": title}, PAPER]).split("\n| 1 |")[1].splitlines()[0]
        assert f"[{written}]({PAPER['abstract_url']})" in row


def test_summary_table_only_when_multiple(lang) -> None:
    assert lang("Summary", "汇总表") not in render.to_markdown([PAPER])
    two = render.to_markdown([PAPER, {**PAPER, "series": "1368", "relevance": 20}])
    assert lang("Summary", "汇总表") in two
    assert lang("Ranking rationale", "排序理由") in two
    assert lang("Priority is calculated by the system", "排序为系统自动计算") in two


def test_empty_digest_message(lang) -> None:
    md = render.to_markdown([])
    assert lang("No new papers found in this check.", "本次检查未发现新论文。") in md
    assert lang("Summary", "汇总表") not in md


def test_html_escapes_user_content() -> None:
    """标题里的 & 和潜在的尖括号必须被转义。"""
    evil = {**PAPER, "title": "Bonds <script>alert(1)</script> & rates"}
    html_out = render.to_html([evil])
    assert "<script>alert(1)</script>" not in html_out
    assert "&lt;script&gt;" in html_out
    assert "&amp; rates" in html_out


def test_html_has_structure(lang) -> None:
    html_out = render.to_html([PAPER, {**PAPER, "series": "1368"}])
    assert html_out.startswith("<!doctype html>")
    assert lang("Summary", "汇总表") in html_out
    assert "Key Takeaway" in html_out
    assert html_out.count("</div>") >= html_out.count("<div") - 1


def test_digest_title(lang) -> None:
    assert lang("no new papers found", "未发现新论文") in render.digest_title(0)
    assert lang("1 new paper found", "1 篇") in render.digest_title(1)
    assert lang("3 new papers", "3 篇") in render.digest_title(3)


def test_paper_without_pdf_url_renders_no_empty_link() -> None:
    """新站论文的 PDF 地址要抓到论文页才有；没抓到时不能在邮件里放一个空链接。"""
    paper = dict(PAPER, abstract_url="https://www.bis.org/publications/working-paper-1370-x",
                 pdf_url="")
    md = render.to_markdown([paper])
    html_out = render.to_html([paper])
    assert "**PDF**" not in md and "<b>PDF</b>" not in html_out
    assert "working-paper-1370-x" in md and "working-paper-1370-x" in html_out
    # 旧的系列入口 wpapers/index.htm 现在会跳到 BIS Papers（另一个系列）
    for out in (md, html_out):
        assert "wpapers/index.htm" not in out
        assert "https://www.bis.org/publications/working-paper" in out


def test_digest_without_a_paper_address_has_no_empty_links() -> None:
    """clear_links 清掉地址之后（WP1323），简报和导出里不能留下 <>、[..]() 或空的 href。"""
    papers = [{"series": s, "title": "T | U", "authors": [], "pub_date": "", "abstract_url": "", "pdf_url": "",
               "findings": "F."} for s in ("1323", "1324")]
    text = render.to_markdown(papers) + render.summary_to_markdown({"series": "1323", "title_zh": "题"}, papers[0])
    assert "<>" not in text and "]()" not in text and "T \\| U" in text
    page = render.to_html(papers)
    assert "href=''" not in page and 'href=""' not in page


def test_an_abstract_is_not_passed_off_as_findings() -> None:
    paper = {"series": "1", "title": "T", "abstract": "Whole abstract."}
    for text in (render.to_markdown([paper]), render.to_html([paper])):
        assert text.count("Whole abstract.") == 1 and "Key Takeaway" not in text
    for text in (render.to_markdown([paper | {"findings": "Result."}]), render.to_html([paper | {"findings": "Result."}])):
        assert "Key Takeaway" in text and text.count("Result.") == 2


def test_the_summary_table_fits_a_phone() -> None:
    """七列的表在手机上会把整封邮件撑宽；收起的三列在下面每篇里都有。"""
    page = render.to_html([PAPER, {**PAPER, "series": "1368"}])
    assert re.search(r"@media \(max-width:600px\)\{[^@]*\.more\{display:none;\}", page)
    assert page.count("<th class='more'>") == 3 and len(re.findall(r"<td class='more\b", page)) == 6
    # 剩下的列很窄，日期和优先级不能从中间断开
    assert page.count("<td class='more no'>2026-07-16</td>") == 2 and re.search(r"\.badge\{[^}]*white-space:nowrap;\}", page)
    summary, papers = page.split("</table>")
    for detail in ("Stefan Avdjiev, Bryan Hardy", "2026-07-16", "JEL matches F3"):
        assert detail in summary and detail in papers
