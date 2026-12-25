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


def test_metadata_excerpt_fills_in_when_the_listing_has_none(conn, monkeypatch) -> None:  # noqa: F811
    db.insert_stub(conn, make_stub("1400"), baseline=False)
    early = PaperDetail(teaser="A summary from the page metadata, long enough to be useful.")
    use_client(monkeypatch, client := FakeClient([], details={"/publ/work1400": early}))
    assert not pipeline.fetch_and_store_detail(conn, client, "/publ/work1400", "Paper").has_summary
    assert db.get_paper(conn, "/publ/work1400")["teaser"] == early.teaser
    db.update_partial(conn, "/publ/work1400", PaperDetail(teaser="Another one from a later visit to the page."))
    assert db.get_paper(conn, "/publ/work1400")["teaser"] == early.teaser


def test_complete_papers_are_not_labeled_provisional(conn, monkeypatch) -> None:  # noqa: F811
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")
    use_client(monkeypatch, FakeClient([make_stub("1370", "2026-07-20"), make_stub("1369")]))
    pipeline.run_check(conn, trigger="test")
    why = db.get_paper(conn, "/publ/work1370")["relevance_why"]
    assert why and "Provisional" not in why


def test_digest_goes_out_before_older_papers_are_completed(conn, monkeypatch) -> None:  # noqa: F811
    """补旧论文再慢、再出错，也不能耽误这一期；一次最多补 RETRY_REPORTED 篇。"""
    use_client(monkeypatch, FakeClient([make_stub("1360")]))
    pipeline.run_check(conn, trigger="baseline")
    old = [make_stub(str(n), "2026-06-01") for n in (1361, 1362, 1363)]
    listing = [make_stub("1370", "2026-07-20"), *old, make_stub("1360")]
    for stub in old:
        db.insert_stub(conn, stub, baseline=False)
    db.mark_reported(conn, [s.path for s in old])
    conn.commit()
    order: list[str] = []

    class Client(FakeClient):
        def fetch_detail(self, path, source_url=""):
            order.append(path[-4:])
            if path.endswith("1363"):
                raise RuntimeError("坏页面")
            return super().fetch_detail(path, source_url)

    monkeypatch.setattr(config, "RETRY_REPORTED", 2)
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    monkeypatch.setattr(pipeline.mailer, "send_digest", lambda papers: (order.append("mail"), (True, "sent"))[1])
    use_client(monkeypatch, Client(listing))
    result = pipeline.run_check(conn, trigger="test")
    assert result.status == "ok" and result.delivered
    assert order == ["1370", "mail", "1363", "1362"]
    assert [db.get_paper(conn, s.path)["detail_fetched"] for s in old] == [0, 1, 0]


def test_archive_failure_leaves_the_paper_for_the_next_check(conn, monkeypatch) -> None:  # noqa: F811
    listing, _ = _new_paper_without_abstract(conn, monkeypatch, PaperDetail())
    use_client(monkeypatch, FakeClient(listing))

    def full_disk(paper):
        raise OSError("no space left")

    with monkeypatch.context() as patch:
        patch.setattr(pipeline.exporter, "write_paper", full_disk)
        pipeline.run_check(conn, trigger="test")
    assert db.get_paper(conn, "/publ/work1370")["detail_fetched"] == 0, "归档没写成，下次还要再来"
    pipeline.run_check(conn, trigger="test")
    assert db.get_paper(conn, "/publ/work1370")["detail_fetched"] == 1


def test_no_more_requests_once_the_client_has_stopped(conn, monkeypatch) -> None:  # noqa: F811
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")

    class Client(FakeClient):
        def fetch_detail(self, path, source_url=""):
            detail = super().fetch_detail(path, source_url)
            self.stopped = "BIS asked for a pause"
            return detail if len(self.fetched) == 0 else PaperDetail()

    client = Client([make_stub(str(n), "2026-07-20") for n in (1370, 1371, 1372)] + [make_stub("1369")])
    use_client(monkeypatch, client)
    result = pipeline.run_check(conn, trigger="test")
    assert result.status == "ok" and result.new_count == 3, "没抓完的也照样进这一期"
    assert len(client.fetched) == 1


def test_empty_listing_fields_do_not_erase_stored_ones(conn) -> None:  # noqa: F811
    full = PaperStub("/publ/work1400", "1400", "Title", ["A. Author"], "2026-12-01",
                     "https://www.bis.org/publications/x", "An excerpt from the listing.")
    db.insert_stub(conn, full, baseline=False)
    db.insert_stub(conn, PaperStub("/publ/work1400", "1400", ""), baseline=False)
    paper = db.row_to_dict(db.get_paper(conn, "/publ/work1400"))
    assert (paper["title"], paper["authors"], paper["pub_date"], paper["teaser"]) == (
        "Title", ["A. Author"], "2026-12-01", "An excerpt from the listing.")
    db.insert_stub(conn, PaperStub("/publ/work1400", "1400", "New title", teaser="A longer excerpt."), baseline=False)
    paper = db.get_paper(conn, "/publ/work1400")
    assert (paper["title"], paper["teaser"]) == ("New title", "A longer excerpt.")


def test_a_page_without_a_sidebar_keeps_the_stored_metadata(conn) -> None:  # noqa: F811
    db.insert_stub(conn, make_stub("1400"), baseline=False)
    db.update_partial(conn, "/publ/work1400", PaperDetail(jel_codes=["F31"], topics=["Debt"], pdf_pages=30))
    db.update_detail(conn, "/publ/work1400", PaperDetail(abstract="Body."))
    paper = db.row_to_dict(db.get_paper(conn, "/publ/work1400"))
    assert (paper["abstract"], paper["jel_codes"], paper["topics"], paper["pdf_pages"]) == ("Body.", ["F31"], ["Debt"], 30)
    db.update_detail(conn, "/publ/work1400", PaperDetail(abstract="Body.", jel_codes=["E52"], pdf_pages=31))
    paper = db.row_to_dict(db.get_paper(conn, "/publ/work1400"))
    assert (paper["jel_codes"], paper["pdf_pages"]) == (["E52"], 31)


def test_records_left_incomplete_by_an_older_parser_are_fetched_again(tmp_path) -> None:
    """旧解析器不认 h2 小标题（WP1380），也把占位句当成摘要（WP162）。升级后各重抓一次，只此一次。"""
    path = tmp_path / "old.db"
    whole = dict(focus="F.", contribution="C.", findings="N.", abstract="A.")
    records = {
        "1380": (False, PaperDetail(abstract="Only the abstract survived.")),
        "1381": (False, PaperDetail(**whole)),
        "1300": (True, PaperDetail(abstract="A baseline paper with one section.")),
        "0162": (True, PaperDetail(abstract="Abstract of BIS Working Papers No. 162")),
        "0411": (True, PaperDetail(abstract="Abstract of BIS Working Papers No 411 We examine how financial expansions end.")),
    }
    with db.session(path) as store:
        for series, (baseline, detail) in records.items():
            db.insert_stub(store, PaperStub(f"/publ/work{series}", series, "T"), baseline=baseline)
            db.update_detail(store, f"/publ/work{series}", detail)
        store.execute("DELETE FROM meta")             # 升级之前的库没有这条记录
    with db.session(path) as store:
        rows = {r["series"]: r for r in store.execute("SELECT * FROM papers")}
        assert {s for s, r in rows.items() if not r["detail_fetched"]} == {"1380", "0162", "0411"}
        assert rows["1380"]["abstract"] and rows["0411"]["abstract"], "补齐之前先留着已有的内容"
        assert rows["0162"]["abstract"] == ""
        db.update_detail(store, "/publ/work1380", PaperDetail(abstract="BIS really has one section here."))
    with db.session(path) as store:
        assert db.get_paper(store, "/publ/work1380")["detail_fetched"] == 1, "不会每次启动都重抓"
