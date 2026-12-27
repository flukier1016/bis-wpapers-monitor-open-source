"""简报、订阅源和研究笔记的完整样张：和 tests/golden/ 里记录下来的逐字比对，少一行、错一个标点都看得见。

有意改了输出之后重录：RECORD=1 python -m pytest tests/test_golden.py，再用 git diff 看改动对不对。
论文都是编的，不用 BIS 的原文。
"""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app import config, db, feed, pipeline, render, summaries
from app.bis import PaperDetail, PaperStub

GOLDEN = Path(__file__).parent / "golden"
SITE = "https://papers.example.org"

NOTE = {
    "series": "1402", "title_zh": "美元基差与 <套利>", "citation": "Hördahl, P., & Lee, A. (2026). The dollar basis.",
    "research_question": "基差为什么不回到零？", "core_findings": ["**价格**：基差随美元走强扩大", "数量：掉期余额下降 12%"],
    "method_and_data": "面板回归，见 PDF 第 5 页", "contribution": "第一次用成交数据。", "limitations": "只有三家银行。",
    "implications": "监管应看期限错配。", "key_takeaway": "美元越强，基差越宽。",
    "key_evidence": [{"anchor": "Table 2", "number": "12%", "detail": "美元升值 1% 时的变化", "sig": "***"}, {"number": "0.3", "detail": "稳健性"},
                     {"detail": "系数 -0.037** 与 0.12***"}],
    "thesis": {"theme": "汇率", "data_sources": "BIS 三年调查", "replicability": "可用 CFETS 数据", "related_series": ["1300", "1287"],
               "research_gaps": ["境内外基差", "期限结构"]},
    "review": {"status": "issues", "rounds": 2, "checked_at": "2026-12-20", "caveats": ["表 3 的单位待核"]},
    "generated_by": "全文精读", "generated_at": "2026-12-21", "pdf_page_offset": 2, "pdf_page_valid_until": 40,
}


@pytest.fixture
def samples(tmp_path, monkeypatch, lang):
    for name, value in (("DB_PATH", tmp_path / "t.db"), ("PUBLIC_URL", SITE), ("TIMEZONE", "Asia/Shanghai"), ("SITE_TITLE", "BIS Working Papers Monitor")):
        monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(render, "now_local", lambda: datetime(2026, 12, 21, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai")))
    page = "https://www.bis.org/publications/"
    whole = PaperDetail(
        focus="Why the dollar basis moves.", contribution="New data on FX swaps & forwards.", findings="A stronger dollar widens the basis by 12%.",
        abstract="We study the dollar basis with trade data. " * 6, jel_codes=["E43", "F31 - Foreign Exchange"], keywords=["dollar funding", "basis"],
        topics=["Exchange rates"], pdf_pages=45, pdf_size_kb=1234, pdf_url=page + "dollar-basis.pdf",
    )
    short = PaperDetail(abstract="Banks and *trees*.", jel_codes=["Q23"], pdf_pages=1)
    papers = [
        ("1402", "The dollar basis & its <limits>", ["Peter Hördahl", "Ann Lee"], "2026-12-18", "dollar-basis", whole),
        ("1401", "Forests [draft]", ["B. Tree"], "2026-12-17", "forests", short),
        ("1400", "Only a title so far", [], "", "title", None),
    ]
    with db.session() as conn:
        db.init(conn)
        summaries.init(conn)
        for series, title, authors, date, slug, detail in papers:
            path = f"/publ/work{series}"
            db.insert_stub(conn, PaperStub(path, series, title, authors, date, source_url=page + slug), baseline=False)
            if detail:
                db.update_detail(conn, path, detail)
        summaries.upsert(conn, NOTE)
        conn.execute("UPDATE papers SET first_seen_at = '2026-12-21T01:00:00+00:00', detail_at = '2026-12-21T01:05:00+00:00'")
        pipeline.rescore(conn)
        yield [db.row_to_dict(row) for row in db.list_papers(conn, db.Filters(sort="relevance"))], summaries.get(conn, "1402")


OUTPUTS = {
    "digest.md": lambda papers, note: render.to_markdown(papers),
    "digest.txt": lambda papers, note: render.to_text(papers),
    "digest.html": lambda papers, note: render.to_html(papers),
    "empty.md": lambda papers, note: render.to_markdown([]),
    "empty.txt": lambda papers, note: render.to_text([]),
    "empty.html": lambda papers, note: render.to_html([]),
    "feed.xml": lambda papers, note: feed.build(papers, base=SITE, link="/feed.atom?q=basis", page="/?q=basis", about="basis").decode().replace("><", ">\n<"),
    "note.md": lambda papers, note: render.summary_to_markdown(note, papers[0]),
}


@pytest.mark.parametrize("name", OUTPUTS)
def test_the_output_is_as_recorded(samples, lang, name) -> None:
    papers, note = samples
    text = OUTPUTS[name](papers, note)
    stem, _dot, ending = name.partition(".")
    recorded = GOLDEN / f"{stem}.{lang}.{ending}"
    if os.environ.get("RECORD"):
        GOLDEN.mkdir(exist_ok=True)
        recorded.write_text(text, encoding="utf-8")
    assert text == recorded.read_text(encoding="utf-8")
