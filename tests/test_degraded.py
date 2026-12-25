"""摘要抓不到时：先用列表摘要顶上，之后补齐，不重发。全部离线。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from app import bis, config, db, pipeline, render
from app.bis import PaperDetail, PaperStub

from test_parser import FIXTURES
from test_pipeline import FakeClient, conn, isolate_side_effects, make_stub, use_client  # noqa: F401


# ---------------------------------------------------------------- 列表摘要与 Topics
def test_listing_cards_carry_a_teaser() -> None:
    stubs, *_ = bis.parse_publications_page((FIXTURES / "listing_2026-12-25.html").read_text(encoding="utf-8"))
    assert all(len(s.teaser) > 60 for s in stubs)
    stubs, *_ = bis.parse_publications_page((FIXTURES / "listing_last_page.html").read_text(encoding="utf-8"))
    assert [s.teaser for s in stubs] == [""] * 4, "早年的「Abstract of BIS Working Papers No. 04」不是摘要"


def test_sidebar_topics_are_read_but_sources_are_not() -> None:
    page = (FIXTURES / "paper_wp1404.html").read_text(encoding="utf-8")
    assert bis.parse_publication_detail(page).topics == ["Crisis management"]
    page = (FIXTURES / "paper_wp1380.html").read_text(encoding="utf-8")
    detail = bis.parse_publication_detail(page)
    assert detail.topics == [], "Sources 那一栏（Bank for International Settlements）不是主题"
    assert detail.pub_date == "2026-10-06"
    assert detail.authors == ["Rafael Guerra", "Gabriel Zelpo"]


def test_page_metadata_only_fills_gaps_in_the_listing(conn, monkeypatch) -> None:  # noqa: F811
    listed = PaperStub("/publ/work1", "1", "One", ["Listed Author"], "2026-07-16", "https://www.bis.org/publications/1")
    bare = PaperStub("/publ/work2", "2", "Two", [], "", "https://www.bis.org/publications/2")
    detail = PaperDetail(abstract="Body.", authors=["Page Author"], pub_date="2026-07-01")
    for stub in (listed, bare):
        db.insert_stub(conn, stub, baseline=False)
        db.update_detail(conn, stub.path, detail)
    rows = [db.row_to_dict(db.get_paper(conn, p)) for p in ("/publ/work1", "/publ/work2")]
    assert (rows[0]["authors"], rows[0]["pub_date"]) == (["Listed Author"], "2026-07-16")
    assert (rows[1]["authors"], rows[1]["pub_date"]) == (["Page Author"], "2026-07-01")


# ---------------------------------------------------------------- 摘要抓不到时的降级
TEASER = "We study exchange rate pass-through to inflation and find that it rises with…"


def _new_paper_without_abstract(conn, monkeypatch, detail: PaperDetail):
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")
    fresh = make_stub("1370", "2026-07-20")
    fresh.teaser = TEASER
    listing = [fresh, make_stub("1369")]
    use_client(monkeypatch, FakeClient(listing, details={"/publ/work1370": detail}))
    return listing, pipeline.run_check(conn, trigger="test")


def test_digest_uses_the_listing_excerpt_when_the_paper_page_fails(conn, monkeypatch) -> None:  # noqa: F811
    _, result = _new_paper_without_abstract(conn, monkeypatch, PaperDetail())
    assert result.new_count == 1
    paper = db.row_to_dict(db.get_paper(conn, "/publ/work1370"))
    assert paper["relevance"] > 0, "不能显示成 0 分、低优先级"
    assert paper["relevance_why"].startswith("Provisional")
    text = Path(result.export_path).read_text(encoding="utf-8")
    assert TEASER in text and "shortened by BIS" in text, "截断的摘要要标明是截断的"
    assert "Key Takeaway" not in text, "没有结论时不出空的 Key Takeaway"
    page = render.to_html([paper])
    assert "rises with…" in page and "shortened by BIS" in page


def test_missing_abstract_is_completed_later_without_a_second_digest(conn, monkeypatch) -> None:  # noqa: F811
    listing, _ = _new_paper_without_abstract(conn, monkeypatch, PaperDetail())
    reported = db.get_paper(conn, "/publ/work1370")["reported_at"]
    assert reported

    later = FakeClient(listing)                        # 这周论文页恢复了
    use_client(monkeypatch, later)
    result = pipeline.run_check(conn, trigger="test")
    assert result.new_count == 0, "补摘要不等于新论文"
    assert later.fetched == ["/publ/work1370"], "只补这一篇，不碰基线论文"
    paper = db.get_paper(conn, "/publ/work1370")
    assert paper["detail_fetched"] == 1 and paper["reported_at"] == reported
    assert not paper["relevance_why"].startswith("Provisional")
    archived = (Path(config.EXPORT_DIR) / "papers" / "work1370.md").read_text(encoding="utf-8")
    assert "Findings text." in archived and TEASER not in archived


def test_page_without_text_still_yields_its_links(conn, monkeypatch) -> None:  # noqa: F811
    """论文页先挂出来、正文还没上：JEL 和 PDF 链接先存，下次继续补正文。"""
    early = PaperDetail(jel_codes=["F31"], topics=["Exchange rates"], pdf_pages=30,
                        pdf_url="https://www.bis.org/publications/1370.pdf")
    _new_paper_without_abstract(conn, monkeypatch, early)
    paper = db.row_to_dict(db.get_paper(conn, "/publ/work1370"))
    assert paper["detail_fetched"] == 0
    assert (paper["jel_codes"], paper["topics"], paper["pdf_pages"]) == (["F31"], ["Exchange rates"], 30)
    assert paper["pdf_url"].endswith("/1370.pdf")
    assert "F31" in paper["relevance_why"], "暂评也用上 JEL"
    db.update_partial(conn, "/publ/work1370", PaperDetail())
    assert db.get_paper(conn, "/publ/work1370")["pdf_url"].endswith("/1370.pdf"), "空值不能盖掉已有的"


def test_old_database_gains_the_new_columns(tmp_path) -> None:
    raw = sqlite3.connect(tmp_path / "old.db")
    raw.executescript(db.SCHEMA)
    raw.executescript("ALTER TABLE papers DROP COLUMN teaser; ALTER TABLE papers DROP COLUMN topics;")
    raw.execute("INSERT INTO papers (path, series, title, first_seen_at) VALUES ('/publ/work1', '1', 'Old', '2026-01-01')")
    raw.commit()
    raw.close()
    with db.session(tmp_path / "old.db") as upgraded:
        paper = db.row_to_dict(db.get_paper(upgraded, "/publ/work1"))
    assert paper["teaser"] == "" and paper["topics"] == []
