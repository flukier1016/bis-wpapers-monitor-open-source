"""摘要抓不到时：先用列表摘要顶上，之后补齐，不重发。全部离线。"""
from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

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


# ---------------------------------------------------------------- 列表上有读不出来的条目
def test_an_odd_listing_entry_is_reported_once_bis_corrects_it(tmp_path, monkeypatch) -> None:
    """BIS 把新论文 1405 的刊号错打成了 1404：别的论文照常报，1404 不受影响，改对之后 1405 补报一次。"""
    from fastapi.testclient import TestClient
    from app.main import app
    from test_parser import _card, _client_for, _listing

    known = _card("1404", title="The real 1404", href="/publications/real", authors="A. Known", date="1 Dec 2026")
    typo = _card("1404", title="Mislabeled", href="/publications/new", authors="B. New", date="18 Dec 2026")
    other = _card("1406", title="Another new one", href="/publications/other", authors="C. Other", date="18 Dec 2026")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "RUN_ON_STARTUP", False)
    monkeypatch.setattr(config, "MIN_LIST_RATIO", 0)
    warning = "The last check could not read every entry of the BIS listing"

    def check(*cards: str) -> pipeline.RunResult:
        session = _client_for([_listing(*cards)], monkeypatch)
        monkeypatch.setattr(pipeline, "BisClient", lambda *a, **k: client)
        client = bis.BisClient(session)
        monkeypatch.setattr(client, "fetch_detail", lambda path, url="": PaperDetail(abstract="Body."))
        with db.session() as store:
            return pipeline.run_check(store)

    with TestClient(app) as web:
        assert check(known).is_baseline and warning not in web.get("/").text
        first = check(typo, other, known)
        assert (first.status, first.new_paths, first.delivered) == ("ok", ["/publ/work1406"], True)
        assert "No 1404 is listed for two different papers: Mislabeled / The real 1404" in first.message
        assert warning in web.get("/").text and "Mislabeled / The real 1404" in web.get("/runs").text
        assert "The real 1404" in web.get("/paper/1404").text, "库里那篇的标题不能被冲掉"

        second = check(typo.replace("No 1404", "No 1405"), other, known)
        assert second.new_paths == ["/publ/work1405"] and second.message == "Found 1 new paper."
        assert warning not in web.get("/").text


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
    raw.executescript("ALTER TABLE papers DROP COLUMN teaser; ALTER TABLE papers DROP COLUMN topics;"
                      "ALTER TABLE runs DROP COLUMN left_out; INSERT INTO runs (started_at, status) VALUES ('2026-01-01', 'ok');")
    raw.execute("INSERT INTO papers (path, series, title, first_seen_at) VALUES ('/publ/work1', '1', 'Old', '2026-01-01')")
    raw.commit()
    raw.close()
    with db.session(tmp_path / "old.db") as upgraded:
        paper = db.row_to_dict(db.get_paper(upgraded, "/publ/work1"))
        assert db.last_run(upgraded)["left_out"] == ""
    assert paper["teaser"] == "" and paper["topics"] == []


def test_metadata_excerpt_fills_in_when_the_listing_has_none(conn, monkeypatch) -> None:  # noqa: F811
    db.insert_stub(conn, make_stub("1400"), baseline=False)
    early = PaperDetail(teaser="A summary from the page metadata, long enough to be useful.")
    use_client(monkeypatch, client := FakeClient([], details={"/publ/work1400": early}))
    assert not pipeline.fetch_and_store_detail(conn, client, "/publ/work1400").has_summary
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
    monkeypatch.setattr(pipeline.mailer, "send_digest", lambda papers, register: (order.append("mail"), (True, "sent"))[1])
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


def test_links_that_come_before_the_abstract_reach_the_archive(conn, monkeypatch) -> None:  # noqa: F811
    listing, _ = _new_paper_without_abstract(conn, monkeypatch, PaperDetail())
    links = PaperDetail(jel_codes=["F31"], pdf_url="https://www.bis.org/publications/working-paper-1370-x.pdf")
    use_client(monkeypatch, FakeClient(listing, {"/publ/work1370": links}))
    file = Path(config.EXPORT_DIR) / "papers" / "work1370.md"

    def full_disk(paper):
        raise OSError("no space left")

    with monkeypatch.context() as patch:
        patch.setattr(pipeline.exporter, "write_paper", full_disk)
        pipeline.run_check(conn, trigger="test")
    assert "F31" not in file.read_text(encoding="utf-8")
    pipeline.run_check(conn, trigger="test")
    assert "F31" in (text := file.read_text(encoding="utf-8")) and links.pdf_url in text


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
    db.update_partial(conn, "/publ/work1400", PaperDetail(jel_codes=["F31"], keywords=["dollar"], topics=["Debt"], pdf_pages=30))
    db.update_partial(conn, "/publ/work1400", PaperDetail(pdf_url="https://www.bis.org/x.pdf"))
    db.update_detail(conn, "/publ/work1400", PaperDetail(abstract="Body."))
    paper = db.row_to_dict(db.get_paper(conn, "/publ/work1400"))
    assert (paper["abstract"], paper["jel_codes"], paper["keywords"], paper["topics"], paper["pdf_pages"], paper["pdf_url"]) == (
        "Body.", ["F31"], ["dollar"], ["Debt"], 30, "https://www.bis.org/x.pdf")
    db.update_detail(conn, "/publ/work1400", PaperDetail(abstract="Body.", jel_codes=["E52"], pdf_pages=31))
    paper = db.row_to_dict(db.get_paper(conn, "/publ/work1400"))
    assert (paper["jel_codes"], paper["pdf_pages"]) == (["E52"], 31)


WHOLE = dict(focus="F.", contribution="C.", findings="N.", abstract="A.")


@pytest.fixture
def older(conn, monkeypatch):  # noqa: F811
    """旧版本留下的库。那时不认 h2 小标题（1380），把占位句当成摘要（0162、0411），也不收 Topics。"""
    records = {
        "1407": (False, PaperDetail(abstract="Only the abstract survived.")),
        "1380": (False, PaperDetail(abstract="Only the abstract survived.")),
        "1381": (False, PaperDetail(**WHOLE, jel_codes=["F34 - International Lending", "G15"])),
        "1300": (True, PaperDetail(abstract="A baseline paper with one section.")),
        "0411": (True, PaperDetail(abstract="Abstract of BIS Working Papers No 411 We examine how financial expansions end.")),
        "0162": (True, PaperDetail(abstract="Abstract of BIS Working Papers No. 162")),
    }
    for series, (baseline, detail) in records.items():
        db.insert_stub(conn, make_stub(series, f"20{int(series) % 100:02d}-01-01"), baseline=baseline)
        db.update_detail(conn, f"/publ/work{series}", detail)
    db.mark_reported(conn, ["/publ/work1380", "/publ/work1381"])
    conn.execute("UPDATE papers SET parser = '', first_seen_at = '2026-01-05T01:00:00+00:00'")
    conn.commit()
    monkeypatch.setattr(config, "MIN_LIST_RATIO", 0)
    return conn


def _page(series: str) -> PaperDetail:
    return PaperDetail(**{name: f"New {name} of {series}." for name in WHOLE}, jel_codes=["F34", "F31"], topics=["Debt"])


def _check(store, monkeypatch, **details) -> tuple[FakeClient, pipeline.RunResult]:
    everything = {row["path"]: _page(row["series"]) for row in store.execute("SELECT * FROM papers")}
    client = FakeClient([make_stub("1380")], {**everything, **{f"/publ/work{k[1:]}": v for k, v in details.items()}})
    use_client(monkeypatch, client)
    return client, pipeline.run_check(store, trigger="test")


def _stored(store, series: str) -> dict:
    return db.row_to_dict(db.get_paper(store, f"/publ/work{series}"))


def test_papers_stored_by_an_older_version_are_completed_once(older, monkeypatch) -> None:
    client, result = _check(older, monkeypatch)
    assert client.fetched[0] == "/publ/work1407" and result.new_count == 1
    assert "New findings of 1407." in Path(result.export_path).read_text(encoding="utf-8"), "要进简报的先补齐，再发"
    assert set(client.fetched[1:]) == {f"/publ/work{n}" for n in ("1380", "1381", "1300", "0411", "0162")}
    for series in ("1407", "1380", "1300", "0411"):
        paper = _stored(older, series)
        assert (paper["findings"], paper["topics"]) == (f"New findings of {series}.", ["Debt"])
    assert _stored(older, "1381")["jel_codes"] == ["F34 - International Lending", "G15", "F31"], "旧站给的 JEL 带释义，留着"
    archive = {p.name for p in (config.EXPORT_DIR / "papers").iterdir()}
    assert archive == {"work1407.md", "work1380.md", "work1381.md"}, "基线论文没有单篇归档"

    client, _ = _check(older, monkeypatch)
    assert client.fetched == [], "只补一次"
    # 退回旧版本用了一阵子：它不认识 parser 这一列，存下的论文又缺了一块
    older.execute("UPDATE papers SET focus = '', findings = '', topics = '[]', parser = '' WHERE series = '1380'")
    client, _ = _check(older, monkeypatch)
    assert client.fetched == ["/publ/work1380"] and _stored(older, "1380")["topics"] == ["Debt"]


def test_completing_an_older_record_never_loses_text(older, monkeypatch) -> None:
    older.execute("""UPDATE papers SET jel_codes = '["F34 - International Lending"]' WHERE series = '0411'""")
    before = {series: _stored(older, series) for series in ("1381", "1380", "1300", "0411")}
    empty = PaperDetail(jel_codes=["Z1"], topics=["Debt"])          # 有页面，没有正文
    _check(older, monkeypatch, w1381=PaperDetail(abstract="A shorter page.", topics=["Debt"]),
           w1380=empty, w0411=empty, w1300=PaperDetail(moved_to="1242"))
    after = {series: _stored(older, series) for series in before}
    assert {name: after["1381"][name] for name in WHOLE} == WHOLE
    assert [after[series]["topics"] for series in after] == [["Debt"], ["Debt"], [], ["Debt"]]
    assert (after["1380"]["jel_codes"], after["0411"]["jel_codes"]) == (["Z1"], ["F34 - International Lending"])
    for series in ("1380", "1300", "0411"):
        assert (after[series]["abstract"], after[series]["detail_fetched"]) == (before[series]["abstract"], 1)
    client, _ = _check(older, monkeypatch)
    assert client.fetched == ["/publ/work1380", "/publ/work0411"], "这次没读到的还要再试；1300 的地址已经是别的论文，不再试"


def test_sections_missing_on_the_new_page_stay(older, monkeypatch) -> None:
    """新页面段数更多，却缺了库里已有的那一段：缺的那段留着旧的。"""
    _check(older, monkeypatch, w1380=PaperDetail(focus="F2.", contribution="C2.", findings="N2.", topics=["Debt"]))
    assert {name: _stored(older, "1380")[name] for name in WHOLE} == dict(
        focus="F2.", contribution="C2.", findings="N2.", abstract="Only the abstract survived.")


def test_a_page_that_was_only_partly_up_is_read_again(conn, monkeypatch) -> None:  # noqa: F811
    """BIS 有时先挂出 Focus，过几天才挂全。只等两个月，之后就当它只有这些。"""
    listing, _ = _new_paper_without_abstract(conn, monkeypatch, PaperDetail(focus="Focus text."))
    assert db.get_paper(conn, "/publ/work1370")["detail_fetched"] == 1
    use_client(monkeypatch, still := FakeClient(listing, {"/publ/work1370": PaperDetail()}))
    pipeline.run_check(conn, trigger="test")
    paper = db.get_paper(conn, "/publ/work1370")
    assert still.fetched == ["/publ/work1370"] and (paper["focus"], paper["detail_fetched"]) == ("Focus text.", 1)
    use_client(monkeypatch, FakeClient(listing))
    pipeline.run_check(conn, trigger="test")
    assert "Findings text." in (Path(config.EXPORT_DIR) / "papers" / "work1370.md").read_text(encoding="utf-8")
    use_client(monkeypatch, done := FakeClient(listing))
    pipeline.run_check(conn, trigger="test")
    conn.execute("UPDATE papers SET abstract = '', first_seen_at = '2020-01-01T00:00:00+00:00'")
    pipeline.run_check(conn, trigger="test")
    assert done.fetched == []


def test_papers_stored_with_a_placeholder_are_read_again(older, monkeypatch) -> None:
    """启动时清掉占位句之后，这些论文（多在基线里）仍要在之后的检查里自动补上。"""
    db.insert_stub(older, make_stub("0100", "2001-01-01"), baseline=True)
    db.drop_placeholders(older)
    client, _ = _check(older, monkeypatch)
    assert _stored(older, "0162")["findings"] == "New findings of 0162."
    assert "/publ/work0100" not in client.fetched, "基线里从来没抓过的，不自动去补"


def test_neither_queue_blocks_the_other(older, monkeypatch) -> None:
    """报过的几篇一直没有正文时，旧解析器存漏的也要轮得到；反过来也一样。"""
    monkeypatch.setattr(config, "RETRY_REPORTED", 2)
    sent = [make_stub(str(n), "2026-07-20") for n in (1390, 1391, 1392)]
    for stub in sent:
        db.insert_stub(older, stub, baseline=False)
    db.mark_reported(older, [s.path for s in sent])
    older.commit()
    empty = {f"w{s.series}": PaperDetail() for s in sent}
    clock = iter(f"2026-12-25T00:{n // 60:02d}:{n % 60:02d}+00:00" for n in range(3000))
    monkeypatch.setattr(db, "utcnow", lambda: next(clock))
    seen = [_check(older, monkeypatch, **empty)[0].fetched[-2:] for _week in range(5)]
    assert [week[0][-4:] for week in seen] == ["1392", "1391", "1390", "1392", "1391"]
    assert {week[1][-4:] for week in seen} == {"1381", "1380", "1300", "0411", "0162"}


def test_completing_is_spread_over_several_checks(older, monkeypatch) -> None:
    monkeypatch.setattr(config, "RETRY_REPORTED", 2)
    older.execute("UPDATE papers SET detail_fetched = 0 WHERE series = '1380'")
    client, _ = _check(older, monkeypatch)
    assert client.fetched == ["/publ/work1407", "/publ/work1380", "/publ/work1381"], "完全没有摘要的先补"
    assert db.needs_detail(older, 10) == ["/publ/work0162", "/publ/work0411", "/publ/work1300"]
    older.execute("UPDATE papers SET pdf_url = '', abstract_url = iif(series = '1300', 'https://www.bis.org/publ/work1300.htm', '')")
    use_client(monkeypatch, FakeClient([], {"/publ/work1300": PaperDetail(**WHOLE, topics=["Debt"], pdf_url="https://www.bis.org/x.pdf")}))
    assert pipeline.refresh_pdf_links(older, 5)["refreshed"] == 1
    assert _stored(older, "1300")["topics"] == ["Debt"], "刷新 PDF 链接时已经打开了论文页，顺带补上"


def test_placeholder_sentences_are_not_abstracts(older) -> None:
    assert db.drop_placeholders(older) == 1 and db.drop_placeholders(older) == 0
    assert (_stored(older, "0162")["abstract"], _stored(older, "0162")["detail_fetched"]) == ("", 0)
    assert "financial expansions" in _stored(older, "0411")["abstract"], "后面还有正文的，补齐之前先留着"


def test_stored_texts_are_tidied_up(conn) -> None:  # noqa: F811
    """光改抓取层不够：读不出摘要时，库里已有的会留着。"""
    wrong = {
        "453": ("BIS Working Papers No 453: Monetary policymakers would benefit from a measure of inflation.", "Monetary policymakers would benefit from a measure of inflation."),
        "430": (". Asymmetric effects of central bank intervention have not been studied much.", "Asymmetric effects of central bank intervention have not been studied much."),
        "249": ("by Alain Chaboud, Benjamin Chiquoine, Erik Hjalmarsson and Mico Loretan", ""),
        "1396": ("A plain excerpt that has been stored by this version of the program.",) * 2,
    }
    for series, (teaser, _expected) in wrong.items():
        db.insert_stub(conn, replace(make_stub(series), teaser=teaser), baseline=True)
    db.insert_stub(conn, replace(make_stub("1268"), title="Decentralized Fi\x02nance", authors=["", "\ufeffN. New", "J.\u200b Doe"]), baseline=True)
    db.update_detail(conn, "/publ/work1268", PaperDetail(abstract="Fi\x02nance without banks.", focus="F."))
    assert db.tidy_texts(conn) == 4 and db.tidy_texts(conn) == 0
    assert {series: _stored(conn, series)["teaser"] for series in wrong} == {series: expected for series, (_teaser, expected) in wrong.items()}
    paper = _stored(conn, "1268")
    assert (paper["title"], paper["authors"], paper["abstract"], paper["focus"]) == ("Decentralized Finance", ["N. New", "J. Doe"], "Finance without banks.", "F.")


@pytest.mark.parametrize("later", ["pdf_url", "jel_codes", "contribution", "abstract"])
@pytest.mark.parametrize("mailed", [True, False])
def test_what_bis_adds_later_is_fetched(conn, monkeypatch, caplog, later, mailed) -> None:  # noqa: F811
    """正文先挂出来，PDF、JEL 或者别的段落过一周才有。寄出去的和还没寄出去的都一样要补。"""
    caplog.set_level("INFO")
    whole = PaperDetail(**WHOLE, jel_codes=["E52"], pdf_url="https://www.bis.org/publications/working-paper-1370-x.pdf")
    listing = [replace(make_stub(n, "2026-12-15"), source_url=f"https://www.bis.org/publications/{n}") for n in ("1369", "1370")]
    clock = iter(f"2026-12-25T00:{n // 60:02d}:{n % 60:02d}+00:00" for n in range(3000))
    monkeypatch.setattr(db, "utcnow", lambda: next(clock))
    monkeypatch.setattr(db, "_partial_since", lambda: "2026-10-26")

    def check(page: PaperDetail, papers=listing) -> list[str]:
        use_client(monkeypatch, client := FakeClient(papers, {"/publ/work1370": page}))
        assert pipeline.run_check(conn, trigger="test", send_email=mailed).status == "ok"
        return client.fetched

    check(whole, listing[:1])
    without = replace(whole, **{later: type(getattr(whole, later))()})
    assert check(without) == ["/publ/work1370"]
    file = Path(config.EXPORT_DIR) / "papers" / "work1370.md"
    first, updated = file.stat().st_mtime_ns, _stored(conn, "1370")["detail_at"]
    assert check(without) == ["/publ/work1370"] and _stored(conn, "1370")["detail_at"] == updated, "没有新东西"
    assert not mailed or file.stat().st_mtime_ns == first, "内容没变，归档不重写"
    assert "Completed" not in caplog.text, "没有补到东西"
    assert check(whole) == ["/publ/work1370"]
    assert ("Completed 1 stored papers" in caplog.text) is mailed
    assert {name: _stored(conn, "1370")[name] for name in (*WHOLE, "jel_codes", "pdf_url")} == {
        **WHOLE, "jel_codes": ["E52"], "pdf_url": whole.pdf_url}
    assert (_stored(conn, "1370")["detail_at"] > updated) is (later == "abstract"), "摘要到了，订阅源里要算更新"
    shown = {"pdf_url": whole.pdf_url, "jel_codes": "E52", "contribution": "C.", "abstract": "A."}[later]
    assert shown in file.read_text(encoding="utf-8")
    assert check(whole) == [], "齐了就不再问"


def test_papers_of_this_digest_do_not_take_the_place_of_older_ones(conn, monkeypatch) -> None:  # noqa: F811
    """每次只补几篇。这一期的几篇刚刚读过，不该又排到等了一周的前面，把名额占掉。"""
    monkeypatch.setattr(config, "RETRY_REPORTED", 1)
    listing = [make_stub("1369", "2026-12-01"), make_stub("1370", "2026-12-08"), make_stub("1371", "2026-12-15"), make_stub("1372", "2026-12-15")]
    for shown, fetched in ((1, []), (2, ["1370"]), (4, ["1372", "1371", "1370"])):
        use_client(monkeypatch, client := FakeClient(listing[:shown], {stub.path: PaperDetail(abstract="A.") for stub in listing}))
        pipeline.run_check(conn, trigger="test")
        assert [path[-4:] for path in client.fetched] == fetched


def test_papers_read_again_for_a_new_parser_count_as_done(older, monkeypatch) -> None:
    """手动补抓时按「还剩几篇」反复调用：读过一遍、内容没变的也算做完了。"""
    pipeline.rescore(older)
    same = {row["path"]: PaperDetail(abstract=row["abstract"]) for row in older.execute("SELECT * FROM papers")}
    use_client(monkeypatch, FakeClient([], same))
    waiting = len(db.needs_detail(older, 50))
    assert pipeline.backfill_details(older, 50) == waiting > 3 and db.needs_detail(older, 50) == []


def test_a_parser_reread_drops_a_stored_supplement_when_the_page_has_no_paper_pdf(conn, monkeypatch) -> None:  # noqa: F811
    """旧解析器把补充材料存成了论文 PDF。重读时这一页没有论文文件，那个地址要清掉。"""
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(
        abstract="Old abstract about credit cycles.",
        pdf_url="https://www.bis.org/publications/working-paper-7-supp.pdf",
        pdf_pages=40,
    ))
    conn.execute("UPDATE papers SET parser = '2' WHERE path = '/publ/work7'")
    conn.commit()
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(
        abstract="Credit cycles widen when banks lend against rising collateral values.")}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert (row["pdf_url"], row["pdf_pages"], row["parser"]) == ("", None, db.PARSER_VERSION)
    assert row["abstract"].startswith("Credit cycles widen")


def test_a_parser_reread_clears_a_stored_error_abstract_when_the_page_is_still_an_error(conn, monkeypatch) -> None:  # noqa: F811
    """旧解析器把维护页存成了摘要。重读时仍是报错页，那句话不能继续留在库里。"""
    stored = "The Bank for International Settlements website is undergoing scheduled maintenance."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '2' WHERE path = '/publ/work7'")
    conn.commit()
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0
    assert stored not in (row["abstract"] or "")


@pytest.mark.parametrize("stored", [
    "JavaScript must be switched on.",
    "Allow cookies to view this page.",
    "This website needs cookies.",
    "To continue, enable JavaScript.",
    "Cookies should be enabled.",
    "Kindly enable JavaScript.",
    "Simply enable JavaScript.",
    "Users must enable JavaScript.",
    "This website uses cookies.",
    "Before continuing, enable JavaScript.",
    "JavaScript must be on.",
    "Accept cookies to see advertising.",
    "We and our partners use cookies.",
    "Your browser is outdated.",
    "Our study of demand uses cookies. Enable JavaScript.",
    "Customers must enable JavaScript.",
    "Hang tight.",
    "Before proceeding, enable JavaScript.",
    "Checking your session.",
    "Hang on.",
    "Give us a moment.",
    "Almost ready.",
    "Login required.",
    "Don't go anywhere.",
    "Please login.",
    "Stick around.",
    "Won't leave.",
    "A code was sent to the registered phone.",
    "The content is almost ready.",
    "Passcode dispatched to the handset.",
    "The document will be available momentarily.",
    "A sign-in code is waiting in the inbox.",
    "The foyer display will update.",
    "Shown digits belong in the lower box.",
    "Reading needs a recorded crumb.",
    "The shutter falls after the blink.",
    "Banks pause at the lobby desk.",
    "The vestibule lamp rose after the blink.",
    "Banks hold consent slips at the wicket.",
    "The vestibule lamp rose after demand.",
    "The lobby rate rose after the nod.",
    "Banks keep cookies at the hatch.",
    "The lobby demand rose after the nod.",
    "We will study the next hatch number.",
    "The checkout desk requires cookie consent.",
    "The lobby demand rose after the rule.",
    "Banks keep cookies after consent.",
    "Banks keep cookie consent on file.",
    "Cookie banners fell after the nod.",
    "We will study whether the hatch is shut.",
    "Cookies used by banks stay lit.",
    "Websites require cookies before login.",
    "The desk checks device cookies during account login.",
    "Cookie banners grew after a statute.",
    "We will study the hatch after sales rose.",
    "Cookies used by banks track the hatch.",
    "This website requires cookies before login.",
    "Cookie banners changed frequency.",
    "We will study whether volumes fell at the hatch.",
    "A merchant website requires cookies before login.",
    "Cookies used by banks predict the hatch.",
    "Cookie banners changed advertising.",
    "We will ask whether volumes fell at the hatch.",
    "The website requires cookies before checkout.",
    "A bank website requires cookies before login.",
    "Cookie banners changed tests.",
    "Tracking cookies changed after privacy on the hatch.",
    "JavaScript is necessary before login on this website.",
    "Cookie tracking changed after privacy on the hatch.",
    "Websites often require cookies at the hatch.",
    "Tracking cookies changed after household on the hatch.",
    "JavaScript is essential before checkout on this website.",
    "Payment pages often require cookies at the hatch.",
    "Cookie tracking changed after disclosure on the hatch.",
    "JavaScript is essential for checkout on this website.",
    "Javascript is mandatory for login on this website.",
    "Payment pages often require javascript at the hatch.",
    "Banks record demand while javascript is essential for checkout.",
    "Cookie bans changed demand until javascript is mandatory for login.",
    "JavaScript is essential during login on this website.",
    "JavaScript is strictly necessary for checkout on this website.",
    "This website demands javascript for login.",
    "Login on this website requires javascript.",
    "The courtyard bell rose after the nod.",
    "Queue chips grew after the swipe.",
    "The spinner changed after the stamp.",
    "Credit grew after the reform while the narthex changed after the stamp.",
    "JavaScript is essential whilst login on this website.",
    "This website insists on javascript for checkout.",
    "This courtyard bell rose after the nod.",
    "Courtyard bell rose after the nod.",
    "Page spinner changed after the stamp.",
    "The east courtyard bell rose after the nod today.",
    "Javascript is essential for using the site.",
    "Javascript is vital on our site.",
    "Javascript is compulsory on the portal.",
    "Quire rose after the nod.",
    "The undercroft changed after the stamp.",
    "Javascript is essential on the dashboard.",
    "Gablet rose after the nod.",
    "Without javascript the dashboard stays blank.",
    "Tester rose after the nod.",
    "The homepage goes dark without javascript.",
    "Badge rose after the nod.",
    "The catalog stays shut without javascript.",
    "Placard rose after the nod.",
    "Javascript remains required for the catalog.",
    "Homepage rose after the nod.",
    "Javascript is advisable for the catalog.",
    "Kicker rose after the nod.",
    "The homepage waits for javascript.",
    "Lede rose after the nod.",
    "The quire bells rose after the nod.",
    "Gudgeons grew after the swipe.",
    "Smallcaps changed after the stamp.",
    "Volumen changed after the stamp.",
    "The catalog sits behind a closed shutter. The badge reader wants another swipe. This host keeps a preference file. The camera requests a slow blink. The archive finishes compiling after lunch. Records remain queued behind the counter. Directory approval sits with the duty officer.",
])
def test_a_current_parser_reread_clears_a_stored_browser_gate(conn, monkeypatch, stored) -> None:  # noqa: F811
    """当前解析器如果已经把浏览器门槛存成摘要，重读时这一页仍是门槛，那句要清掉。"""
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.commit()
    assert db.get_paper(conn, "/publ/work7")["parser"] == db.PARSER_VERSION
    pipeline.fetch_and_store_detail(conn, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}), "/publ/work7")
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0
    assert stored not in (row["abstract"] or "")


def test_backfill_rereads_a_parser_3_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """解析器升版后，旧的浏览器门槛摘要要再读一次，页面仍是门槛就清掉。"""
    stored = "This website needs cookies."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '3' WHERE path = '/publ/work7'")
    conn.commit()
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_27_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """当前版本号之前存下的浏览器门槛也要再读一次，页面仍是门槛就清掉。"""
    stored = "JavaScript is essential before checkout on this website."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '27' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_28_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-28 存下的 javascript 门槛也要再读一次，页面仍是门槛就清掉。"""
    stored = "JavaScript is essential for checkout on this website."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '28' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_29_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-29 存下的 javascript 门槛也要再读一次，页面仍是门槛就清掉。"""
    stored = "JavaScript is essential during login on this website."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '29' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_31_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-31 存下的 javascript 门槛也要再读一次，页面仍是门槛就清掉。"""
    stored = "Javascript is essential for using the site."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '31' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_50_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-50 存下的页面物件变化也要再读一次，页面仍是门槛就清掉。"""
    stored = "Foxing grew after the swipe."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '50' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_55_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-55 存下的页面物件变化也要再读一次，页面仍是门槛就清掉。"""
    stored = "Pressstart rose after the nod."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '55' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_keeps_a_parser_55_real_abstract_when_the_page_is_temporarily_a_gate(conn, monkeypatch) -> None:  # noqa: F811
    """parser-55 存下的真正摘要，重读时即使这一页暂时是门槛，也不能清掉。"""
    real = "Payment verification required by correspondent banks raises the cost of cross-border remittances."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=real))
    conn.execute("UPDATE papers SET parser = '55' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == real and row["detail_fetched"] == 1 and row["parser"] == "55"


def test_backfill_rereads_a_parser_54_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-54 存下的页面物件变化也要再读一次，页面仍是门槛就清掉。"""
    stored = "Pressstart rose after the nod."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '54' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_keeps_a_parser_54_real_abstract_when_the_page_is_temporarily_a_gate(conn, monkeypatch) -> None:  # noqa: F811
    """parser-54 存下的真正摘要，重读时即使这一页暂时是门槛，也不能清掉。"""
    real = "Payment verification required by correspondent banks raises the cost of cross-border remittances."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=real))
    conn.execute("UPDATE papers SET parser = '54' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == real and row["detail_fetched"] == 1 and row["parser"] == "54"


def test_backfill_rereads_a_parser_53_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-53 存下的页面物件变化也要再读一次，页面仍是门槛就清掉。"""
    stored = "Pressstart rose after the nod."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '53' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_keeps_a_parser_53_real_abstract_when_the_page_is_temporarily_a_gate(conn, monkeypatch) -> None:  # noqa: F811
    """parser-53 存下的真正摘要，重读时即使这一页暂时是门槛，也不能清掉。"""
    real = "Payment verification required by correspondent banks raises the cost of cross-border remittances."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=real))
    conn.execute("UPDATE papers SET parser = '53' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == real and row["detail_fetched"] == 1 and row["parser"] == "53"


def test_backfill_rereads_a_parser_52_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-52 存下的页面物件变化也要再读一次，页面仍是门槛就清掉。"""
    stored = "Pressstart rose after the nod."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '52' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_keeps_a_parser_52_real_abstract_when_the_page_is_temporarily_a_gate(conn, monkeypatch) -> None:  # noqa: F811
    """parser-52 存下的真正摘要，重读时即使这一页暂时是门槛，也不能清掉。"""
    real = "Payment verification required by correspondent banks raises the cost of cross-border remittances."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=real))
    conn.execute("UPDATE papers SET parser = '52' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == real and row["detail_fetched"] == 1 and row["parser"] == "52"


def test_backfill_rereads_a_parser_51_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-51 存下的页面物件变化也要再读一次，页面仍是门槛就清掉。"""
    stored = "Ibmplex rose after the nod."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '51' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_keeps_a_parser_51_real_abstract_when_the_page_is_temporarily_a_gate(conn, monkeypatch) -> None:  # noqa: F811
    """parser-51 存下的真正摘要，重读时即使这一页暂时是门槛，也不能清掉。"""
    real = "Payment verification required by correspondent banks raises the cost of cross-border remittances."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=real))
    conn.execute("UPDATE papers SET parser = '51' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == real and row["detail_fetched"] == 1 and row["parser"] == "51"


def test_backfill_keeps_a_parser_50_real_abstract_when_the_page_is_temporarily_a_gate(conn, monkeypatch) -> None:  # noqa: F811
    """parser-50 存下的真正摘要，重读时即使这一页暂时是门槛，也不能清掉。"""
    real = "Payment verification required by correspondent banks raises the cost of cross-border remittances."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=real))
    conn.execute("UPDATE papers SET parser = '50' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == real and row["detail_fetched"] == 1 and row["parser"] == "50"


def test_backfill_rereads_a_parser_49_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-49 存下的页面物件变化也要再读一次，页面仍是门槛就清掉。"""
    stored = "Letterspacing grew after the swipe."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '49' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_keeps_a_parser_49_real_abstract_when_the_page_is_temporarily_a_gate(conn, monkeypatch) -> None:  # noqa: F811
    """parser-49 存下的真正摘要，重读时即使这一页暂时是门槛，也不能清掉。"""
    real = "Payment verification required by correspondent banks raises the cost of cross-border remittances."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=real))
    conn.execute("UPDATE papers SET parser = '49' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == real and row["detail_fetched"] == 1 and row["parser"] == "49"


def test_backfill_rereads_a_parser_48_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-48 存下的页面物件变化也要再读一次，页面仍是门槛就清掉。"""
    stored = "Typecase changed after the stamp."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '48' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_47_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-47 存下的页面物件变化也要再读一次，页面仍是门槛就清掉。"""
    stored = "Smallcaps changed after the stamp."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '47' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_46_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-46 存下的页面物件变化也要再读一次，页面仍是门槛就清掉。"""
    stored = "Brevier grew after the swipe."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '46' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_45_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-45 存下的页面物件变化也要再读一次，页面仍是门槛就清掉。"""
    stored = "Endleaf rose after the nod."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '45' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_44_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-44 存下的页面物件变化也要再读一次，页面仍是门槛就清掉。"""
    stored = "Pilcrow rose after the nod."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '44' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_43_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-43 存下的页面物件变化也要再读一次，页面仍是门槛就清掉。"""
    stored = "Superscript rose after the nod."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '43' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_42_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-42 存下的页面物件变化也要再读一次，页面仍是门槛就清掉。"""
    stored = "Ellipsis rose after the nod."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '42' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_41_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-41 存下的 javascript 门槛也要再读一次，页面仍是门槛就清掉。"""
    stored = "The homepage waits for javascript after sales fell."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '41' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_40_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-40 存下的 javascript 门槛也要再读一次，页面仍是门槛就清掉。"""
    stored = "The homepage waits for javascript."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '40' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_39_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-39 存下的 javascript 门槛也要再读一次，页面仍是门槛就清掉。"""
    stored = "Javascript is advisable for the catalog."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '39' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_38_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-38 存下的 javascript 门槛也要再读一次，页面仍是门槛就清掉。"""
    stored = "Javascript remains required for the catalog."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '38' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_37_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-37 存下的 javascript 门槛也要再读一次，页面仍是门槛就清掉。"""
    stored = "The catalog stays shut without javascript."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '37' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_36_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-36 存下的 javascript 门槛也要再读一次，页面仍是门槛就清掉。"""
    stored = "The homepage goes dark without javascript."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '36' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_35_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-35 存下的 javascript 门槛也要再读一次，页面仍是门槛就清掉。"""
    stored = "Without javascript the dashboard stays blank."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '35' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_34_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-34 存下的 javascript 门槛也要再读一次，页面仍是门槛就清掉。"""
    stored = "Javascript is essential on the dashboard."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '34' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_33_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-33 存下的 javascript 门槛也要再读一次，页面仍是门槛就清掉。"""
    stored = "Javascript is compulsory on the portal."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '33' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_32_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-32 存下的 javascript 门槛也要再读一次，页面仍是门槛就清掉。"""
    stored = "Javascript is vital on our site."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '32' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_backfill_rereads_a_parser_30_browser_gate_and_clears_it(conn, monkeypatch) -> None:  # noqa: F811
    """parser-30 存下的 javascript 门槛也要再读一次，页面仍是门槛就清掉。"""
    stored = "JavaScript is essential whilst login on this website."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.execute("UPDATE papers SET parser = '30' WHERE path = '/publ/work7'")
    conn.commit()
    assert "/publ/work7" in db.needs_detail(conn, 5)
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0


def test_a_reread_clears_a_stored_long_notice_page_when_the_page_is_still_that_notice(conn, monkeypatch) -> None:  # noqa: F811
    """库里已经存着一页长门槛时，重读若仍是那一页，那句不能继续留着。"""
    stored = (
        "The catalog sits behind a closed shutter. The badge reader wants another swipe. "
        "This host keeps a preference file. The camera requests a slow blink. "
        "The archive finishes compiling after lunch. Records remain queued behind the counter. "
        "Directory approval sits with the duty officer."
    )
    stub = make_stub("7")
    stub.source_url = "https://www.bis.org/publications/paper-7"
    db.insert_stub(conn, stub, baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=stored))
    conn.commit()
    text = (
        '<div class="publication-sidebar__tags">BIS Working Paper 7</div>'
        f'<div class="text__component"><h4>Abstract</h4><p>{stored}</p></div>'
    )
    session = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text=text)))
    with session, bis.BisClient(session) as client:
        pipeline.fetch_and_store_detail(conn, client, "/publ/work7")
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == "" and row["detail_fetched"] == 0
    assert stored not in (row["abstract"] or "")


def test_a_current_parser_reread_keeps_a_real_abstract_when_the_page_is_temporarily_a_gate(conn, monkeypatch) -> None:  # noqa: F811
    """真正的摘要不能因为这一次抓到浏览器门槛就被清掉。"""
    real = "Payment verification required by correspondent banks raises the cost of cross-border remittances."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=real))
    conn.commit()
    pipeline.fetch_and_store_detail(conn, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}), "/publ/work7")
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == real and row["detail_fetched"] == 1 and row["parser"] == db.PARSER_VERSION


def test_backfill_keeps_a_parser_3_real_abstract_when_the_page_is_temporarily_a_gate(conn, monkeypatch) -> None:  # noqa: F811
    """旧解析器存下的真正摘要，重读时即使这一页暂时是浏览器门槛，也不能清掉。"""
    real = "Payment verification required by correspondent banks raises the cost of cross-border remittances."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=real))
    conn.execute("UPDATE papers SET parser = '3' WHERE path = '/publ/work7'")
    conn.commit()
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == real and row["detail_fetched"] == 1 and row["parser"] == "3"


def test_a_parser_reread_keeps_a_real_abstract_when_the_page_is_temporarily_an_error(conn, monkeypatch) -> None:  # noqa: F811
    """真正的摘要不能因为这一次抓到报错页就被清掉。"""
    real = "Credit cycles widen when banks lend against rising collateral values."
    db.insert_stub(conn, make_stub("7"), baseline=False)
    db.update_detail(conn, "/publ/work7", PaperDetail(abstract=real))
    conn.execute("UPDATE papers SET parser = '2' WHERE path = '/publ/work7'")
    conn.commit()
    use_client(monkeypatch, FakeClient([], {"/publ/work7": PaperDetail(error_page=True)}))
    pipeline.backfill_details(conn, 5)
    row = db.get_paper(conn, "/publ/work7")
    assert row["abstract"] == real and row["detail_fetched"] == 1 and row["parser"] == "2"


def test_missing_parts_are_not_awaited_forever(conn) -> None:  # noqa: F811
    db.insert_stub(conn, make_stub("1370"), baseline=False)
    db.update_detail(conn, "/publ/work1370", PaperDetail(abstract="A."))
    db.mark_reported(conn, ["/publ/work1370"])
    for age, waiting in ((59, True), (61, False)):
        conn.execute("UPDATE papers SET first_seen_at = ?", ((datetime.now(timezone.utc) - timedelta(days=age)).isoformat(),))
        assert db.is_partial(db.get_paper(conn, "/publ/work1370")) is waiting
        assert db.reported_incomplete(conn, 5) == (["/publ/work1370"] if waiting else [])
