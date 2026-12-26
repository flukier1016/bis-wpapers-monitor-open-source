"""去重 / 基线播种 / 简报流程测试（不触网，BisClient 全部打桩）。"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import config, db, identity, pipeline
from app.bis import PaperDetail, PaperStub


class FakeClient:
    """按预设脚本返回列表与详情，并记录被抓过哪些 path。"""

    stopped = ""
    unreadable: list[str] = []

    def __init__(self, stubs: list[PaperStub], details: dict[str, PaperDetail] | None = None):
        self.stubs = stubs
        self.details = details or {}
        self.fetched: list[str] = []
        self.sources: dict[str, str] = {}   # path -> 抓详情时传进来的论文页地址

    def __enter__(self) -> "FakeClient":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def close(self) -> None:
        return None

    def fetch_list(self) -> list[PaperStub]:
        return list(self.stubs)

    def fetch_detail(self, path: str, source_url: str = "") -> PaperDetail:
        self.fetched.append(path)
        self.sources[path] = source_url
        return self.details.get(
            path,
            PaperDetail(
                focus="Focus text long enough to matter.",
                contribution="Contribution text.",
                findings="Findings text.",
                abstract="Abstract text about monetary policy and the yield curve.",
                jel_codes=["E52 - Monetary Policy"],
                keywords=["monetary policy"],
                pdf_pages=30,
                authors=["A. Author"],
            ),
        )


def make_stub(series: str, date: str = "2026-07-16") -> PaperStub:
    return PaperStub(
        path=f"/publ/work{series}",
        series=series,
        title=f"Paper {series} on exchange rate dynamics",
        authors=["A. Author"],
        pub_date=date,
    )


@pytest.fixture
def conn(tmp_path: Path):
    connection = db.connect(tmp_path / "test.db")
    db.init(connection)
    yield connection
    connection.close()


@pytest.fixture(autouse=True)
def isolate_side_effects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """归档与基线标记写到 tmp，邮件默认关闭，护栏阈值下调到适合小样本。"""
    monkeypatch.setattr(config, "EXPORT_DIR", tmp_path / "archive")
    monkeypatch.setattr(config, "BASELINE_MARKER", tmp_path / ".baselined")
    monkeypatch.setattr(config, "EMAIL_ENABLED", False)
    monkeypatch.setattr(config, "FETCH_DELAY_MS", 0)
    monkeypatch.setattr(config, "MIN_BASELINE_PAPERS", 1)
    monkeypatch.setattr(config, "MIN_LIST_RATIO", 0.9)


def use_client(monkeypatch: pytest.MonkeyPatch, client: FakeClient) -> None:
    monkeypatch.setattr(pipeline, "BisClient", lambda *a, **k: client)


# ---------------------------------------------------------------- 基线播种
def test_first_run_seeds_baseline_without_reporting(conn, monkeypatch, lang) -> None:
    client = FakeClient([make_stub("1369"), make_stub("1368"), make_stub("1367")])
    use_client(monkeypatch, client)

    result = pipeline.run_check(conn, trigger="test")

    assert result.is_baseline is True
    assert result.new_count == 0, "首次运行绝不能把历史论文当成新论文"
    assert result.listed_count == 3
    assert result.message.startswith(lang("Baseline complete", "基线播种完成"))
    # 基线论文全部入库且已标记为已报告
    assert db.count_papers(conn) == 3
    assert db.unreported(conn) == []
    # 基线阶段不该逐篇抓详情（1300+ 篇会打爆 BIS）
    assert client.fetched == []


def test_second_run_with_no_changes_reports_nothing(conn, monkeypatch, lang) -> None:
    stubs = [make_stub("1369"), make_stub("1368")]
    use_client(monkeypatch, FakeClient(stubs))
    pipeline.run_check(conn, trigger="baseline")

    use_client(monkeypatch, FakeClient(stubs))
    result = pipeline.run_check(conn, trigger="test")

    assert result.is_baseline is False
    assert result.new_count == 0
    assert result.message == lang("No new papers found.", "本次检查未发现新论文。")


# ---------------------------------------------------------------- 增量发现
def test_new_paper_is_detected_and_detailed(conn, monkeypatch) -> None:
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")

    client = FakeClient([make_stub("1370", "2026-07-20"), make_stub("1369")])
    use_client(monkeypatch, client)
    result = pipeline.run_check(conn, trigger="test")

    assert result.new_count == 1
    assert result.new_paths == ["/publ/work1370"]
    assert client.fetched == ["/publ/work1370"], "只应为新论文抓详情"

    row = db.get_paper(conn, "/publ/work1370")
    assert row["detail_fetched"] == 1
    assert row["findings"] == "Findings text."
    assert row["relevance"] > 0
    assert row["relevance_why"]


def test_same_paper_never_reported_twice(conn, monkeypatch) -> None:
    """需求 2 的核心保证：跑三次，同一篇只进一次简报。"""
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")

    new_list = [make_stub("1370", "2026-07-20"), make_stub("1369")]
    use_client(monkeypatch, FakeClient(new_list))
    first = pipeline.run_check(conn, trigger="test")

    use_client(monkeypatch, FakeClient(new_list))
    second = pipeline.run_check(conn, trigger="test")

    use_client(monkeypatch, FakeClient(new_list))
    third = pipeline.run_check(conn, trigger="test")

    assert first.new_count == 1
    assert second.new_count == 0
    assert third.new_count == 0
    assert db.get_paper(conn, "/publ/work1370")["reported_at"] is not None


def test_multiple_new_papers_sorted_by_relevance(conn, monkeypatch) -> None:
    use_client(monkeypatch, FakeClient([make_stub("1360")]))
    pipeline.run_check(conn, trigger="baseline")

    high = PaperDetail(
        focus="f", contribution="c", findings="fi",
        abstract="This paper studies the yield curve, term premium and foreign exchange.",
        jel_codes=["E43 - Interest Rates", "F31 - Foreign Exchange"],
        keywords=["yield curve", "foreign exchange"], pdf_pages=30,
    )
    low = PaperDetail(
        focus="f", contribution="c", findings="fi",
        abstract="This paper studies medieval agricultural land tenure.",
        jel_codes=["N53 - Economic History"], keywords=["land tenure"], pdf_pages=95,
    )
    client = FakeClient(
        [make_stub("1371", "2026-07-20"), make_stub("1372", "2026-07-20"), make_stub("1360")],
        details={"/publ/work1371": low, "/publ/work1372": high},
    )
    use_client(monkeypatch, client)
    result = pipeline.run_check(conn, trigger="test")

    assert result.new_count == 2
    # 高相关度的排前面
    assert result.new_paths[0] == "/publ/work1372"
    rows = db.unreported(conn)
    assert rows == []  # 已全部标记为已报告


# ---------------------------------------------------------------- 健壮性
def test_detail_failure_still_reports_paper(conn, monkeypatch) -> None:
    """抓详情失败不能导致论文被吞掉——标题和链接照样要报出去。"""
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")

    client = FakeClient(
        [make_stub("1370", "2026-07-20"), make_stub("1369")],
        details={"/publ/work1370": PaperDetail()},   # 全空 = 抓取失败
    )
    use_client(monkeypatch, client)
    result = pipeline.run_check(conn, trigger="test")

    assert result.new_count == 1
    row = db.get_paper(conn, "/publ/work1370")
    assert row["detail_fetched"] == 0, "空详情应保持未抓取状态，下次重试"
    assert row["reported_at"] is not None, "但论文本身仍应被报告"


@pytest.mark.parametrize("job", ["check", pipeline.backfill_details, pipeline.refresh_pdf_links])
def test_a_paper_that_breaks_the_parser_does_not_stop_the_others(conn, monkeypatch, caplog, job) -> None:
    class Odd(FakeClient):
        def fetch_detail(self, path, source_url=""):
            if path.endswith("1371"):
                raise RuntimeError("a page like no other")
            return super().fetch_detail(path, source_url)

    page = PaperDetail(abstract="A.", pdf_url="https://www.bis.org/publications/x.pdf")
    if job == "check":
        use_client(monkeypatch, FakeClient([make_stub("1369")]))
        pipeline.run_check(conn)
        use_client(monkeypatch, Odd([make_stub(n, "2026-07-20") for n in ("1372", "1371", "1370")] + [make_stub("1369")]))
        result = pipeline.run_check(conn)
        assert (result.status, result.new_count, result.delivered) == ("ok", 3, True), "抓不到摘要的那篇也要报"
    else:
        for series in ("1370", "1371", "1372"):
            _legacy_then_new_site(conn, series, "2026-07-20")
        use_client(monkeypatch, Odd([], {f"/publ/work{n}": page for n in (1370, 1372)}))
        job(conn, 10)
    assert "a page like no other" in caplog.text
    assert [bool(db.get_paper(conn, f"/publ/work{n}")["abstract"]) for n in (1370, 1371, 1372)] == [True, False, True]


def test_nothing_is_sent_while_the_archive_cannot_be_written(conn, monkeypatch) -> None:
    """归档没写成就先不发，也不标成已报告：下次重来，一封都不会少。"""
    sent: list[int] = []
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    monkeypatch.setattr(pipeline.mailer, "send_digest", lambda papers, register: (sent.append(len(papers)) is None, "sent"))
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn)
    use_client(monkeypatch, FakeClient([make_stub("1370", "2026-07-20"), make_stub("1369")]))
    with monkeypatch.context() as patch:
        patch.setattr(pipeline.exporter, "write_digest", _raise_disk_full)
        result = pipeline.run_check(conn)
    assert (result.status, sent) == ("error", []) and "No space left" in result.message
    assert db.recent_runs(conn, 1)[0]["status"] == "error" and db.last_delivery(conn) is None
    assert pipeline.run_check(conn).new_count == 1 and sent == [1]
    assert db.unreported(conn) == []


def _raise_disk_full(*_args, **_kwargs) -> None:
    raise OSError(28, "No space left on device")


@pytest.mark.parametrize("wanted, sends, answer, status", [
    (True, True, True, "sent"), (True, True, False, "failed: X"), (True, False, True, "skipped (no new papers)"),
    (False, True, True, "skipped (no new papers)"),
])
def test_a_week_without_papers(conn, monkeypatch, wanted, sends, answer, status) -> None:
    """MAIL_ON_EMPTY=true 时也寄一封；没寄出去要说出来，好让调度器当天再试。"""
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn)
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    monkeypatch.setattr(config, "MAIL_ON_EMPTY", wanted)
    calls: list[int] = []
    monkeypatch.setattr(pipeline.mailer, "send_empty_notice", lambda: calls.append(1) or (answer, "sent" if answer else "failed: X"))
    result = pipeline.run_check(conn, send_email=sends)
    assert (result.email_status, result.notice_failed) == (status, not answer) and len(calls) == (wanted and sends)
    assert db.recent_runs(conn, 1)[0]["email_status"] == status


@pytest.mark.parametrize("state, hours, noticed", [("sent", 1, False), ("partly_sent", 1, False), ("assumed_sent", 1, False),
                                                   ("failed", 1, True), ("sent", 13, True)])
def test_no_empty_notice_right_after_a_digest(conn, monkeypatch, state, hours, noticed) -> None:
    """定时检查那会儿正好在手动查，或者简报刚寄出就被重启：一小时后的重试不能再来一封「没有新论文」。"""
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn)
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    monkeypatch.setattr(config, "MAIL_ON_EMPTY", True)
    calls: list[int] = []
    monkeypatch.setattr(pipeline.mailer, "send_empty_notice", lambda: calls.append(1) or (True, "sent"))
    at = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    with monkeypatch.context() as patch:
        patch.setattr(db, "utcnow", lambda: at)
        db.settle_delivery(conn, db.open_delivery(conn, 1, ["/publ/work1369"]), state)
    assert pipeline.run_check(conn).email_status == ("sent" if noticed else "skipped (no new papers)")
    assert len(calls) == noticed


def test_a_digest_the_server_did_not_confirm_is_still_marked_reported(conn, monkeypatch) -> None:
    """当成失败的话，每次重试都再寄一封。"""
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)

    def send(papers, register):
        register()
        return pipeline.mailer.Outcome(True, "probably sent (the mail server did not confirm it)", confirmed=False)

    monkeypatch.setattr(pipeline.mailer, "send_digest", send)
    result = _seed_then_new(conn, monkeypatch)
    assert result.delivered and db.unreported(conn) == []
    assert db.last_delivery(conn)["status"] == "assumed_sent"


def test_the_state_of_a_delivery_is_kept(conn, monkeypatch) -> None:
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    outcome = pipeline.mailer.Outcome(True, "sent to 1 recipient (1 refused)", ("bob@example.org",))
    monkeypatch.setattr(pipeline.mailer, "send_digest", lambda papers, register: outcome)
    result = _seed_then_new(conn, monkeypatch)
    assert result.delivered and db.unreported(conn) == [], "其他人收到了，不能为他一个整封重发"
    assert db.last_delivery(conn)["status"] == "partly_sent" and "bob" not in db.last_delivery(conn)["detail"]


def test_network_error_marks_run_failed(conn, monkeypatch) -> None:
    class Boom(FakeClient):
        def fetch_list(self):
            raise RuntimeError("BIS unreachable")

    db.insert_stub(conn, make_stub("1370"), baseline=False)
    db.mark_reported(conn, ["/publ/work1370"])              # 报过、还缺摘要的一篇
    use_client(monkeypatch, client := Boom([]))
    result = pipeline.run_check(conn, trigger="test")

    assert result.status == "error"
    assert "BIS unreachable" in result.error
    run = db.recent_runs(conn, 1)[0]
    assert run["status"] == "error"
    assert client.fetched == [], "列表都打不开，就别再为旧论文去敲门"


def test_an_emptied_database_is_noticed(conn, monkeypatch, caplog, lang) -> None:
    """数据库被换掉之后只能重新播种，这中间发布的论文不会再报，所以要留下醒目的记录。"""
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn)
    assert config.BASELINE_MARKER.exists() and "CRITICAL" not in {record.levelname for record in caplog.records}
    conn.execute("DELETE FROM papers")
    assert pipeline.run_check(conn).is_baseline
    lost = [record.getMessage() for record in caplog.records if record.levelname == "CRITICAL"]
    assert len(lost) == 1 and lang("earlier state was lost", "历史状态已丢失") in lost[0]


def test_run_history_recorded(conn, monkeypatch) -> None:
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")
    use_client(monkeypatch, FakeClient([make_stub("1370", "2026-07-20"), make_stub("1369")]))
    pipeline.run_check(conn, trigger="schedule")

    runs = db.recent_runs(conn, 10)
    assert len(runs) == 2
    assert runs[0]["trigger"] == "schedule"
    assert runs[0]["new_count"] == 1
    assert runs[1]["is_baseline"] == 1


# ---------------------------------------------------------------- 投递正确性回归
# 以下每个测试都对应一个曾经真实存在的缺陷。核心不变式：
# "已报告"这个戳只有在确认送达之后才能打，否则论文会永久消失。
def _seed_then_new(conn, monkeypatch, **run_kwargs):
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")
    use_client(monkeypatch, FakeClient([make_stub("1370", "2026-07-20"), make_stub("1369")]))
    return pipeline.run_check(conn, trigger="test", **run_kwargs)


def test_smtp_failure_does_not_mark_reported(conn, monkeypatch) -> None:
    """发信失败必须保持未报告，下周重试 —— 否则一次密码过期就永久吞掉一篇论文。"""
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    monkeypatch.setattr(
        pipeline.mailer, "send_digest",
        lambda papers, register: (False, "failed: SMTPAuthenticationError: 535"),
    )
    result = _seed_then_new(conn, monkeypatch)

    assert result.new_count == 1
    assert result.delivered is False
    assert "failed" in result.email_status
    assert db.get_paper(conn, "/publ/work1370")["reported_at"] is None
    failed = db.last_delivery(conn)
    assert (failed["status"], failed["paths"]) == ("failed", '["/publ/work1370"]') and db.has_unreported(conn, failed), "监控靠它发现信没送到"
    # 下次运行必须重新报告它
    use_client(monkeypatch, client := FakeClient([make_stub("1370", "2026-07-20"), make_stub("1369")]))
    monkeypatch.setattr(pipeline.mailer, "send_digest", lambda papers, register: (True, "sent"))
    retry = pipeline.run_check(conn, trigger="retry")
    assert retry.new_count == 1 and retry.delivered is True
    assert client.fetched == [], "摘要上次就有了，不用再抓"
    assert db.get_paper(conn, "/publ/work1370")["reported_at"] is not None


def test_dry_run_does_not_consume_papers(conn, monkeypatch) -> None:
    """演练模式不能把论文标记掉，否则演练一次就永远收不到那封简报。"""
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    monkeypatch.setattr(pipeline.mailer, "send_digest", lambda p, register: (True, "sent"))
    result = _seed_then_new(conn, monkeypatch, send_email=False)

    assert result.new_count == 1
    assert result.delivered is False
    assert db.get_paper(conn, "/publ/work1370")["reported_at"] is None


def test_successful_send_marks_reported(conn, monkeypatch) -> None:
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    monkeypatch.setattr(pipeline.mailer, "send_digest", lambda p, register: (True, "sent -> x"))
    result = _seed_then_new(conn, monkeypatch)

    assert result.delivered is True
    assert db.get_paper(conn, "/publ/work1370")["reported_at"] is not None
    rows = list(conn.execute("SELECT status FROM deliveries"))
    assert [r["status"] for r in rows] == ["sent"]


def test_crash_in_send_window_is_reconciled_not_resent(conn, monkeypatch, caplog) -> None:
    """进程在"已发信、未打戳"的窗口里被杀：重启对账应按已送达处理，不重复发送。"""
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)

    def send_then_die(papers, register):
        register()
        raise KeyboardInterrupt("进程被杀")

    monkeypatch.setattr(pipeline.mailer, "send_digest", send_then_die)
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")
    use_client(monkeypatch, FakeClient([make_stub("1370", "2026-07-20"), make_stub("1369")]))
    with pytest.raises(KeyboardInterrupt):
        pipeline.run_check(conn, trigger="test")

    # 崩溃后的残局：投递卡在 sending，论文仍未报告
    assert [r["status"] for r in conn.execute("SELECT status FROM deliveries")] == ["sending"]
    assert db.get_paper(conn, "/publ/work1370")["reported_at"] is None

    assert db.latest_digest(conn)[0] == []
    sent_at = db.last_delivery(conn)["created_at"]
    with monkeypatch.context() as patch:
        patch.setattr(db, "utcnow", lambda: "2099-01-01T00:00:00+00:00")
        fixed = db.reconcile_interrupted(conn)
    assert fixed["papers"] == 1 and db.latest_digest(conn)[1] == sent_at, "日期是寄出的那天，不是重启的那天"
    assert db.get_paper(conn, "/publ/work1370")["reported_at"] is not None
    assert [r["status"] for r in conn.execute("SELECT status FROM deliveries")] == ["assumed_sent"]
    # 信不一定到了：日志点名是哪几篇，「最近一期」和运行记录也看得到，好让人自己转发
    assert "may not have arrived: No 1370" in caplog.text
    assert [paper["series"] for paper in db.latest_digest(conn)[0]] == ["1370"]
    run = db.recent_runs(conn, 1)[0]
    assert (run["status"], run["listed_count"], run["new_count"], run["email_status"]) == (
        "interrupted", 2, 1, "probably sent (the process was stopped while sending)")

    # 对账之后再跑一次，不能再发同一篇
    sent: list[list[str]] = []
    monkeypatch.setattr(
        pipeline.mailer, "send_digest",
        lambda papers, register: (sent.append([p["path"] for p in papers]), (True, "sent"))[1],
    )
    use_client(monkeypatch, FakeClient([make_stub("1370", "2026-07-20"), make_stub("1369")]))
    again = pipeline.run_check(conn, trigger="after-restart")
    assert again.new_count == 0
    assert sent == []


@pytest.mark.parametrize("dies", [True, False])
def test_a_digest_that_was_sent_can_be_looked_up(conn, monkeypatch, dies) -> None:
    """信寄出去了，记下「检查做完了」之前进程被杀，或者库恰好写不进。「最近一期」里要有它。"""
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    monkeypatch.setattr(pipeline.mailer, "send_digest", lambda papers, register: (register(), (True, "sent to 1 recipient"))[1])
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn)
    use_client(monkeypatch, FakeClient([make_stub("1371", "2026-07-20"), make_stub("1370", "2026-07-20"), make_stub("1369")]))
    finish, calls = db.finish_run, []

    def broken_once(*args, **kwargs) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise KeyboardInterrupt("进程被杀") if dies else sqlite3.OperationalError("database is locked")
        finish(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(db, "finish_run", broken_once)
        if dies:
            with pytest.raises(KeyboardInterrupt):
                pipeline.run_check(conn)
        else:
            assert pipeline.run_check(conn).status == "error"
    for _again in range(2):
        assert db.reconcile_interrupted(conn)["papers"] == 0
        assert {paper["series"] for paper in db.latest_digest(conn)[0]} == {"1370", "1371"}
        run = db.recent_runs(conn, 1)[0]
        assert (run["status"], run["new_count"], run["email_status"]) == ("interrupted" if dies else "error", 2, "sent to 1 recipient")
    assert db.unreported(conn) == []
    # 正常记完的运行，对账一个字都不改
    use_client(monkeypatch, FakeClient([make_stub("1372", "2026-07-27"), make_stub("1371", "2026-07-20"), make_stub("1370", "2026-07-20"), make_stub("1369")]))
    pipeline.run_check(conn)
    conn.execute("UPDATE runs SET finished_at = '2099-01-01T00:00:00+00:00', email_status = 'as recorded' WHERE id = (SELECT max(id) FROM runs)")
    before = [tuple(run) for run in db.recent_runs(conn, 9)]
    db.reconcile_interrupted(conn)
    assert [tuple(run) for run in db.recent_runs(conn, 9)] == before


def test_a_stop_before_the_mail_server_answers_loses_nothing(conn, monkeypatch) -> None:
    """主机封了 SMTP 端口时，连接要干等 45 秒，使用者多半就在这时重启。信没有交出去，不能当成「可能已送达」。"""
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)

    def die_while_connecting(papers, register):
        raise KeyboardInterrupt("进程被杀")

    monkeypatch.setattr(pipeline.mailer, "send_digest", die_while_connecting)
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")
    use_client(monkeypatch, FakeClient([make_stub("1370", "2026-07-20"), make_stub("1369")]))
    with pytest.raises(KeyboardInterrupt):
        pipeline.run_check(conn, trigger="test")
    assert db.reconcile_interrupted(conn)["papers"] == 0
    assert [r["series"] for r in db.unreported(conn)] == ["1370"]


def test_a_digest_that_could_not_be_recorded_is_not_sent_again(conn, monkeypatch) -> None:
    """信发出去了，紧接着写库失败（库被别的程序锁着）。进程没有重启，下一次尝试也不能再寄一封。"""
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    sent: list[int] = []
    monkeypatch.setattr(pipeline.mailer, "send_digest", lambda papers, register: (register(), sent.append(len(papers)), (True, "sent"))[2])
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")
    use_client(monkeypatch, FakeClient([make_stub("1370", "2026-07-20"), make_stub("1369")]))

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(db, "mark_reported", locked)
        patch.setattr(db, "finish_run", locked)
        with pytest.raises(sqlite3.OperationalError):
            pipeline.run_check(conn, trigger="schedule")
    assert pipeline.run_check(conn, trigger="retry").new_count == 0 and sent == [1]
    assert [r["status"] for r in conn.execute("SELECT status FROM runs ORDER BY id")] == ["ok", "interrupted", "ok"]


@pytest.mark.parametrize("saved", [True, False])
def test_a_registration_that_was_not_saved_leaves_no_trace(conn, tmp_path, saved) -> None:
    """有的网络盘用不了 WAL，别人正读着库时提交会失败。留在事务里的话，下一次提交会把它存下，重启后就当成「可能已送达」。"""
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA busy_timeout=0")
    db.set_meta(conn, "digest", "kept")
    if saved:
        conn.commit()
    reader = sqlite3.connect(tmp_path / "test.db")
    reading = reader.execute("SELECT * FROM sqlite_master")
    reading.fetchone()                                              # 没读完，锁就一直占着
    with pytest.raises(sqlite3.OperationalError):
        db.open_delivery(conn, 1, ["/publ/work1370"])
    reading.close()
    reader.close()
    delivery = db.open_delivery(conn, 1, ["/publ/work1370"])
    assert [row["id"] for row in db.stuck_deliveries(conn)] == [delivery] and db.get_meta(conn, "digest") == "kept"


def test_delivery_and_reported_mark_are_saved_together(conn, monkeypatch, tmp_path) -> None:
    """分两次提交的话，进程死在中间就会把同一期再发一遍。"""
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    monkeypatch.setattr(pipeline.mailer, "send_digest", lambda papers, register: (True, "sent"))
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")
    seen: list[tuple[bool, bool]] = []
    settle = db.settle_delivery

    def spy(connection, *args):
        other = db.connect(tmp_path / "test.db")      # 另一个连接只看得到已提交的内容
        seen.append((connection.execute("SELECT reported_at FROM papers WHERE series = '1370'").fetchone()[0] is not None,
                     other.execute("SELECT reported_at FROM papers WHERE series = '1370'").fetchone()[0] is not None))
        other.close()
        settle(connection, *args)

    monkeypatch.setattr(db, "settle_delivery", spy)
    use_client(monkeypatch, FakeClient([make_stub("1370", "2026-07-20"), make_stub("1369")]))
    pipeline.run_check(conn, trigger="test")
    assert seen == [(True, False)], "结算时标记已经写好、但还没单独提交"


def test_external_mode_never_marks_papers_by_itself(conn, monkeypatch) -> None:
    """这个进程不发信，直接调 /admin/run 也不能把论文算作已报告。"""
    monkeypatch.setattr(config, "EXTERNAL_MAILER", True)
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")
    use_client(monkeypatch, FakeClient([make_stub("1370", "2026-07-20"), make_stub("1369")]))
    result = pipeline.run_check(conn, trigger="manual")
    assert (result.new_count, result.delivered) == (1, False)
    assert len(db.unreported(conn)) == 1


def test_stuck_external_delivery_is_treated_as_failed(conn) -> None:
    """外部代发（GitHub Actions）未回调确认时，必须判为未送达并重试。

    这与进程内发信的处理刚好相反：
      * 进程内发信卡在 sending -> 邮件很可能已经出去了，按已送达处理，避免重复轰炸
      * 外部代发卡在 sending   -> 代发方没回调，说明多半没发出去，判为失败下次重试
    偶尔重复一封，远好过静默漏掉一整周。
    """
    db.insert_stub(conn, make_stub("1370", "2026-07-20"), baseline=False)
    conn.commit()
    delivery_id = db.open_delivery(
        conn, 1, ["/publ/work1370"], channel="external"
    )

    fixed = db.reconcile_interrupted(conn)

    assert fixed["external_failed"] == 1
    assert fixed["papers"] == 0, "外部代发不应把论文标记为已报告"
    row = db.get_delivery(conn, delivery_id)
    assert row["status"] == "failed"
    assert db.get_paper(conn, "/publ/work1370")["reported_at"] is None
    assert [r["path"] for r in db.unreported(conn)] == ["/publ/work1370"]


def test_stuck_smtp_delivery_still_assumed_sent(conn) -> None:
    """进程内发信的语义保持不变，不能被外部代发的改动带偏。"""
    db.insert_stub(conn, make_stub("1371", "2026-07-20"), baseline=False)
    conn.commit()
    delivery_id = db.open_delivery(conn, 1, ["/publ/work1371"])   # 默认 smtp

    fixed = db.reconcile_interrupted(conn)

    assert fixed["papers"] == 1
    assert db.get_delivery(conn, delivery_id)["status"] == "assumed_sent"
    assert db.get_paper(conn, "/publ/work1371")["reported_at"] is not None


def test_confirmed_external_delivery_marks_reported(conn) -> None:
    db.insert_stub(conn, make_stub("1372", "2026-07-20"), baseline=False)
    conn.commit()
    delivery_id = db.open_delivery(
        conn, 1, ["/publ/work1372"], channel="external"
    )

    db.mark_reported(conn, ["/publ/work1372"])
    db.settle_delivery(conn, delivery_id, "sent", "由外部代发确认送达")

    assert db.get_delivery(conn, delivery_id)["status"] == "sent"
    assert db.get_paper(conn, "/publ/work1372")["reported_at"] is not None
    assert db.unreported(conn) == []


def test_interrupted_run_is_visible_to_last_run(conn, monkeypatch) -> None:
    """卡在 running 的运行会让 last_run 读到过期记录，进而误触发启动补跑。"""
    db.start_run(conn, "killed")
    conn.commit()
    assert db.last_run(conn) is None          # 修复前：running 被过滤掉，永远看不见

    db.reconcile_interrupted(conn)
    last = db.last_run(conn)
    assert last is not None and last["status"] == "interrupted"


# ---------------------------------------------------------------- 完整性护栏
def test_short_list_aborts_incremental_run(conn, monkeypatch, lang) -> None:
    """BIS 返回残缺列表时必须中止，否则下次这些论文会被当成新论文重发一遍。"""
    monkeypatch.setattr(config, "MIN_BASELINE_PAPERS", 1)
    use_client(monkeypatch, FakeClient([make_stub(str(1300 + i)) for i in range(20)]))
    pipeline.run_check(conn, trigger="baseline")

    use_client(monkeypatch, FakeClient([make_stub("1300")]))   # 只回来 1 篇
    result = pipeline.run_check(conn, trigger="test")

    assert result.status == "error"
    assert lang("partial listing", "残缺响应") in result.error


def test_short_list_aborts_baseline(conn, monkeypatch, lang) -> None:
    monkeypatch.setattr(config, "MIN_BASELINE_PAPERS", 500)
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    result = pipeline.run_check(conn, trigger="baseline")

    assert result.status == "error"
    assert lang("nothing was stored", "中止") in result.error
    assert db.is_empty(conn)


# ---------------------------------------------------------------- 遗留论文
def test_carried_over_paper_gets_detail_on_next_run(conn, monkeypatch) -> None:
    """上次发信失败留下的论文，这次必须补齐摘要，不能带着空摘要被发出去。"""
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    monkeypatch.setattr(pipeline.mailer, "send_digest", lambda p, register: (False, "failed"))

    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")
    # 第一次：详情抓取失败 + 发信失败，论文留在未报告队列里且没有摘要
    use_client(monkeypatch, FakeClient(
        [make_stub("1370", "2026-07-20"), make_stub("1369")],
        details={"/publ/work1370": PaperDetail()},
    ))
    pipeline.run_check(conn, trigger="first")
    assert db.get_paper(conn, "/publ/work1370")["detail_fetched"] == 0
    assert db.get_paper(conn, "/publ/work1370")["focus"] == ""

    # 第二次：列表里没有任何"新"论文，但遗留的那篇必须被补上摘要
    monkeypatch.setattr(pipeline.mailer, "send_digest", lambda p, register: (True, "sent"))
    client = FakeClient([make_stub("1370", "2026-07-20"), make_stub("1369")])
    use_client(monkeypatch, client)
    result = pipeline.run_check(conn, trigger="second")

    assert client.fetched == ["/publ/work1370"], "遗留论文没有被补抓详情"
    assert db.get_paper(conn, "/publ/work1370")["focus"] != ""
    assert result.delivered is True


def test_metadata_only_detail_stays_retryable(conn, monkeypatch) -> None:
    """只拿到作者/JEL 而没有摘要正文，不能算抓取成功，否则永久退出重试队列。"""
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")
    use_client(monkeypatch, FakeClient(
        [make_stub("1370", "2026-07-20"), make_stub("1369")],
        details={"/publ/work1370": PaperDetail(authors=["A"], jel_codes=["E52 - x"])},
    ))
    pipeline.run_check(conn, trigger="test")

    assert db.get_paper(conn, "/publ/work1370")["detail_fetched"] == 0
    assert "/publ/work1370" in db.needs_detail(conn, 10)


def test_corrected_title_is_refreshed(conn, monkeypatch) -> None:
    """BIS 事后更正标题时，库里应当跟着更新，但不能动已抓的摘要和报告状态。"""
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")
    before = db.get_paper(conn, "/publ/work1369")

    fixed = make_stub("1369")
    fixed.title = "Corrected title"
    use_client(monkeypatch, FakeClient([fixed]))
    pipeline.run_check(conn, trigger="test")

    after = db.get_paper(conn, "/publ/work1369")
    assert after["title"] == "Corrected title"
    assert after["reported_at"] == before["reported_at"]


def _paper(number: str, title: str, *authors: str) -> PaperStub:
    slug = "-".join(re.findall(r"[a-z]+", title.lower()))
    return PaperStub(f"/publ/work{number}", number, title, list(authors), "2026-07-16",
                     f"https://www.bis.org/publications/working-paper-{number}-{slug}")


TARIFFS, PROTECTION = ("Tariffs and trade diversion", "X. Example"), ("Who pays for protection?", "X. Example")
SAVING, GOLD = ("Household saving in ageing societies", "Y. Beispiel"), ("Gold", "Z. Ejemplo")


BATCH = {str(10 + n): (f"{word} in the long run", f"{letter}. Author") for n, (letter, word) in enumerate(
    zip("ABCDEFG", ("Rates", "Debt", "Trade", "Housing", "Labour", "Energy", "Money")))}


def _checks(conn, monkeypatch, *listings: dict[str, tuple[str, ...]]) -> list[list[str]]:
    """逐周检查，返回每周报了哪几篇（标题）。摘要里写着抓取时的标题，用来看内容有没有张冠李戴。"""
    monkeypatch.setattr(config, "MIN_LIST_RATIO", 0)
    reported = []
    for listing in listings:
        stubs = [_paper(number, *paper) for number, paper in listing.items()]
        use_client(monkeypatch, FakeClient(stubs, {
            s.path: PaperDetail(abstract=f"Text of {s.title}.", jel_codes=["E52"]) for s in stubs}))
        result = pipeline.run_check(conn, trigger="test")
        assert result.status == "ok", result.error
        reported.append([db.get_paper(conn, path)["title"] for path in result.new_paths])
    for row in conn.execute("SELECT * FROM papers WHERE detail_fetched = 1"):
        assert row["abstract"] == f"Text of {row['title']}.", "标题和摘要要是同一篇的"
    titles = [row["title"] for row in conn.execute("SELECT title FROM papers")]
    assert not {paper["title"] for paper in db.parked(conn).values()} & set(titles), "回来了的论文不再另外收着"
    return reported


@pytest.mark.parametrize("listings, expected", [
    # 新论文先标成 1324，下周改成 1325，真正的 1324 上架
    ([{"1": GOLD}, {"1": GOLD, "1324": TARIFFS}, {"1": GOLD, "1325": TARIFFS, "1324": SAVING}],
     [[], [TARIFFS[0]], [SAVING[0]]]),
    # 两篇标反了，下周对调：都报过了，谁也不再报
    ([{"1": GOLD}, {"1": GOLD, "1324": TARIFFS, "1325": SAVING}, {"1": GOLD, "1325": TARIFFS, "1324": SAVING}],
     [[], [TARIFFS[0], SAVING[0]], []]),
    # 挤到别人的刊号上，原来那篇从列表里消失了
    ([{"1": GOLD}, {"1": GOLD, "1324": TARIFFS, "1325": SAVING}, {"1": GOLD, "1325": TARIFFS}],
     [[], [TARIFFS[0], SAVING[0]], []]),
    ([{"1": GOLD}, {"1": GOLD, "1324": TARIFFS, "1325": PROTECTION}, {"1": GOLD, "1325": TARIFFS}],
     [[], [TARIFFS[0], PROTECTION[0]], []]),
    # 标错的在基线里：真正的 1324 是没见过的，要报
    ([{"1": GOLD, "1324": TARIFFS}, {"1": GOLD, "1325": TARIFFS, "1324": SAVING}], [[], [SAVING[0]]]),
    # 刊号给了另一篇，原来那篇不知去向：报过的要重新报，基线里的只换内容
    ([{"1": GOLD}, {"1": GOLD, "1324": TARIFFS}, {"1": GOLD, "1324": SAVING}], [[], [TARIFFS[0]], [SAVING[0]]]),
    ([{"1": GOLD, "1324": TARIFFS}, {"1": GOLD, "1324": SAVING}], [[], []]),
    # 标题改得面目全非，但作者没换：还是那一篇，摘要重抓一次
    ([{"1": GOLD}, {"1": GOLD, "1324": TARIFFS}, {"1": GOLD, "1324": PROTECTION}], [[], [TARIFFS[0]], []]),
    # 新论文挂着下一篇的标题，下周改对，下一篇也上架：标题搬了家，论文没有
    ([{"1": GOLD}, {"1": GOLD, "1324": (SAVING[0], "X. Example")}, {"1": GOLD, "1324": TARIFFS, "1325": SAVING}],
     [[], [SAVING[0]], [SAVING[0]]]),
    # 两篇的标题登反了，作者没登反
    ([{"1": GOLD}, {"1": GOLD, "1324": (SAVING[0], "X. Example"), "1325": (TARIFFS[0], "Y. Beispiel")},
      {"1": GOLD, "1324": TARIFFS, "1325": SAVING}], [[], [SAVING[0], TARIFFS[0]], []]),
    # 刊号和标题里的错字同一周改正，名字的写法也换了；原来的刊号空着，或者给了别人
    ([{"1": GOLD}, {"1": GOLD, "1324": ("Tariffs and trade diverzion", "Xaver Example")}, {"1": GOLD, "1325": TARIFFS}],
     [[], ["Tariffs and trade diverzion"], []]),
    ([{"1": GOLD}, {"1": GOLD, "1324": ("Tariffs and trade diverzion", "Xaver Éxample")}, {"1": GOLD, "1325": TARIFFS, "1324": SAVING}],
     [[], ["Tariffs and trade diverzion"], [SAVING[0]]]),
    # 对调刊号的同一周，标题里的错字也改了；两篇的作者不同，或者是同一位
    ([{"1": GOLD}, {"1": GOLD, "1324": ("Tariffs and trade diverzion", "X. Example"), "1325": SAVING}, {"1": GOLD, "1325": TARIFFS, "1324": SAVING}],
     [[], ["Tariffs and trade diverzion", SAVING[0]], []]),
    ([{"1": GOLD}, {"1": GOLD, "1324": ("Tariffs and trade diverzion", "X. Example"), "1325": ("Who pays for protektion?", "X. Example")},
      {"1": GOLD, "1325": TARIFFS, "1324": PROTECTION}], [[], ["Tariffs and trade diverzion", "Who pays for protektion?"], []]),
    # 改了刊号，原来的刊号给了同一位作者的另一篇新论文
    ([{"1": GOLD}, {"1": GOLD, "1324": ("Tariffs and trade diverzion", "X. Example")}, {"1": GOLD, "1325": TARIFFS, "1324": PROTECTION}],
     [[], ["Tariffs and trade diverzion"], [PROTECTION[0]]]),
    # 刊号给了别人，自己缺席一周，再带着新刊号回来
    ([{"1": GOLD}, {"1": GOLD, "1324": TARIFFS, "1325": SAVING}, {"1": GOLD, "1325": TARIFFS}, {"1": GOLD, "1325": TARIFFS, "1326": SAVING}],
     [[], [TARIFFS[0], SAVING[0]], [], []]),
    # 同一批的七篇都差了一位
    ([{"1": GOLD}, {"1": GOLD, **BATCH}, {"1": GOLD, "10": SAVING, **{str(int(n) + 1): paper for n, paper in BATCH.items()}}],
     [[], [paper[0] for paper in BATCH.values()], [SAVING[0]]]),
])
def test_a_corrected_number_moves_with_its_paper(conn, monkeypatch, listings, expected) -> None:
    assert [sorted(week) for week in _checks(conn, monkeypatch, *listings)] == [sorted(week) for week in expected]


def test_a_paper_with_a_new_number_is_read_again(conn) -> None:
    """地址没变、只改了刊号时也一样：PDF 的文件名带着刊号。没抓过的旧论文不必因此去抓。"""
    for number, baseline in (("11", True), ("12", False), ("13", True)):
        db.insert_stub(conn, PaperStub(f"/publ/work{number}", number, f"Paper {number}"), baseline=baseline)
    db.update_detail(conn, "/publ/work11", PaperDetail(abstract="An abstract."))
    conn.execute("UPDATE papers SET parser = 'kept' WHERE detail_fetched = 0")
    conn.execute("UPDATE papers SET tried_at = '2026-12-01'")
    db.renumber(conn, {f"/publ/work{n}": PaperStub(f"/publ/work{n + 10}", str(n + 10), f"Paper {n}") for n in (11, 12, 13)}, [])
    assert [(row["series"], row["parser"], row["tried_at"]) for row in conn.execute("SELECT * FROM papers ORDER BY series")] == [
        ("21", "", ""), ("22", "", ""), ("23", "kept", "2026-12-01")]


def test_an_unsent_digest_stays_replaceable_when_other_papers_are_confirmed(conn) -> None:
    for number in ("11", "12"):
        db.insert_stub(conn, PaperStub(f"/publ/work{number}", number, "Paper"), baseline=False)
    db.set_meta(conn, "digest", "2026-12-21 /publ/work11")
    db.mark_reported(conn, ["/publ/work12"])
    assert db.get_meta(conn, "digest") == "2026-12-21 /publ/work11"
    db.mark_reported(conn, ["/publ/work11"])
    assert db.get_meta(conn, "digest") == ""


def _archive() -> dict[str, str]:
    root = Path(config.EXPORT_DIR)
    return {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8") for p in root.rglob("*.md")}


def test_the_archive_follows_a_corrected_number(conn, monkeypatch) -> None:
    _checks(conn, monkeypatch, {"1": GOLD}, {"1": GOLD, "1324": TARIFFS})
    first = {name: text for name, text in _archive().items() if name.startswith("digests/")}
    _checks(conn, monkeypatch, {"1": GOLD, "1325": TARIFFS})
    archived = _archive()
    assert "papers/work1324.md" not in archived and "work1325" in archived["README.md"] and "work1324" not in archived["README.md"]
    assert "No 1325" in archived["papers/work1325.md"] and "working-paper-1325-tariffs" in archived["papers/work1325.md"]
    assert [row["series"] for row in db.latest_digest(conn)[0]] == ["1325"], "最近一期还是那一篇，只是刊号改了"

    _checks(conn, monkeypatch, {"1": GOLD, "1325": TARIFFS, "1324": SAVING})
    archived = _archive()
    assert SAVING[0] in archived["papers/work1324.md"] and TARIFFS[0] in archived["papers/work1325.md"]
    assert len([name for name in archived if name.startswith("digests/")]) == 2
    assert all(archived[name] == text for name, text in first.items()), "送出去的那份简报原样留着"

    _checks(conn, monkeypatch, {"1": GOLD, "1325": TARIFFS, "1324": ("Bank runs", "W. Exemple")})       # 1324 又给了另一篇
    assert len([name for name in _archive() if name.startswith("digests/")]) == 3


def test_the_text_of_another_paper_is_not_kept(conn, monkeypatch) -> None:
    """标题整个换了，存着的摘要多半是别的论文的：新页面上没有的段落，不能拿旧的来补。"""
    whole = PaperDetail("Focus.", "Contribution.", "Findings.", "Abstract.", ["E52"], ["money"], ["Banks"], pdf_pages=9, pdf_url="https://www.bis.org/old.pdf")
    stored = ("focus", "contribution", "findings", "abstract", "jel_codes", "keywords", "topics", "pdf_pages", "pdf_url")
    use_client(monkeypatch, FakeClient([_paper("1", *GOLD)]))
    pipeline.run_check(conn, trigger="baseline")
    for title, detail, expected in (
        (TARIFFS[0], whole, whole),
        (TARIFFS[0] + ".", PaperDetail(), whole),
        (PROTECTION[0], PaperDetail(abstract="Another."), PaperDetail(abstract="Another.")),
    ):
        use_client(monkeypatch, FakeClient([_paper("1", *GOLD), _paper("1324", title, "X. Example")], {"/publ/work1324": detail}))
        pipeline.run_check(conn)
        paper = db.row_to_dict(db.get_paper(conn, "/publ/work1324"))
        assert [paper[name] for name in stored] == [getattr(expected, name) for name in stored], title


def test_a_digest_that_was_not_sent_is_replaced_after_a_correction_too(conn, monkeypatch) -> None:
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    monkeypatch.setattr(pipeline.mailer, "send_digest", lambda papers, register: (False, "failed: X"))
    _checks(conn, monkeypatch, {"1": GOLD}, {"1": GOLD, "1324": TARIFFS}, {"1": GOLD, "1325": TARIFFS})
    assert sorted(name.split("/")[0] for name in _archive()) == ["README.md", "digests", "papers"]


def test_a_late_confirmation_reaches_the_right_paper(conn, monkeypatch) -> None:
    """外部代发的确认晚到了一周，那篇论文的刊号已经改过，原来的刊号是另一篇新论文。"""
    monkeypatch.setattr(config, "EXTERNAL_MAILER", True)
    _checks(conn, monkeypatch, {"1": GOLD}, {"1": GOLD, "1324": TARIFFS})
    delivery = db.open_delivery(conn, 1, ["/publ/work1324"], channel="external")
    _checks(conn, monkeypatch, {"1": GOLD, "1325": TARIFFS, "1324": SAVING})
    assert json.loads(db.get_delivery(conn, delivery)["paths"]) == ["/publ/work1325"]


def test_a_correction_that_cannot_be_archived_is_not_stored(conn, monkeypatch) -> None:
    """单篇归档写不成时整个回滚，下次重来；不然库里改了，归档永远停在旧刊号。"""
    _checks(conn, monkeypatch, {"1": GOLD}, {"1": GOLD, "1324": TARIFFS})
    before = conn.execute("SELECT * FROM papers").fetchall()
    use_client(monkeypatch, FakeClient([_paper("1", *GOLD), _paper("1325", *TARIFFS), _paper("1324", *SAVING)]))
    with monkeypatch.context() as patch:
        patch.setattr(pipeline.exporter, "write_paper", _raise_disk_full)
        assert pipeline.run_check(conn).status == "error"
    assert conn.execute("SELECT * FROM papers").fetchall() == before and "papers/work1324.md" in _archive()
    assert pipeline.run_check(conn).new_paths == ["/publ/work1324"] and "papers/work1325.md" in _archive()


def test_corrected_titles_and_authors_reach_the_archive(conn, monkeypatch) -> None:
    _checks(conn, monkeypatch, {"1": GOLD}, {"1": GOLD, "1324": TARIFFS})
    conn.execute("UPDATE papers SET focus = 'F.', contribution = 'C.', findings = 'N.', pdf_url = 'https://www.bis.org/x.pdf'")
    use_client(monkeypatch, client := FakeClient([_paper("1", "Gold again", *GOLD[1:]),
                                                  replace(_paper("1324", TARIFFS[0] + " revisited", "X. Example", "N. Ew"), pub_date="2026-07-17")]))
    pipeline.run_check(conn)
    text = _archive()["papers/work1324.md"]
    assert "Tariffs and trade diversion revisited" in text and "X. Example, N. Ew" in text and "2026-07-17" in text
    assert "papers/work1.md" not in _archive(), "基线论文没有归档"
    row = db.get_paper(conn, "/publ/work1324")
    assert (row["title"], json.loads(row["authors"]), row["pub_date"]) == (TARIFFS[0] + " revisited", ["X. Example", "N. Ew"], "2026-07-17")
    assert client.fetched == [], "标题只改了几个字，摘要不用重抓"


@pytest.mark.parametrize("date, noted", [("2021-05-26", False), (datetime.now(timezone.utc).date().isoformat(), True)])
def test_two_entries_under_one_number_keep_the_known_paper(conn, monkeypatch, date, noted) -> None:
    """WP944 新旧两个标题各有一条。另一条也可能是标错了刊号的新论文，近期的要说出来。"""
    known, other = (replace(_paper("944", title, "S. Same"), pub_date=date) for title in ("Income inequality and small firms", "Job creation"))
    use_client(monkeypatch, FakeClient([known]))
    pipeline.run_check(conn, trigger="baseline")
    use_client(monkeypatch, client := FakeClient([replace(other, twins=[known])]))
    result = pipeline.run_check(conn)
    assert db.get_paper(conn, known.path)["title"] == known.title and client.fetched == [] and result.new_count == 0
    assert result.left_out == (["No 944 is listed twice; Job creation was left out in favor of Income inequality and small firms"] if noted else [])
    assert db.recent_runs(conn, 1)[0]["left_out"] == "".join(result.left_out)


def test_the_page_address_tells_papers_apart() -> None:
    """刊号改了、地址没变的，跟着地址走；同一个地址换成了不相干的内容，就不算同一篇。"""
    page = "https://www.bis.org/publications/working-paper-7-draft"
    known = {"/publ/work7": identity.Known("Draft title", ["A. Lee"], page)}
    moved = PaperStub("/publ/work8", "8", "Final title of the paper", ["Ann Lee"], source_url=page)
    assert identity.match(known, {moved.path: moved}).moves == {"/publ/work7": moved}
    reused = replace(moved, authors=["B. Kim"])
    assert identity.match(known, {reused.path: reused}) == identity.Matches()


def test_a_reused_number_keeps_each_abstract_with_its_own_paper(conn, monkeypatch) -> None:
    """同一刊号、同一标题换了作者，原来那篇出现在另一个刊号上：摘要跟着作者走，新的那篇要报。"""
    lee, kim = ("Credit cycles", "Anna Lee"), ("Credit cycles", "Bo Kim")
    assert _checks(conn, monkeypatch, {"1": GOLD, "7": lee}, {"1": GOLD, "7": kim, "8": lee}) == [[], [kim[0]]]
    moved, replacement = db.get_paper(conn, "/publ/work8"), db.get_paper(conn, "/publ/work7")
    assert json.loads(moved["authors"]) == ["Anna Lee"] and moved["reported_at"]
    assert json.loads(replacement["authors"]) == ["Bo Kim"]
    assert replacement["abstract"] == "Text of Credit cycles."


def test_two_papers_that_swap_numbers_are_not_mailed_again(conn, monkeypatch) -> None:
    lee, kim = ("Credit cycles", "Anna Lee"), ("Credit cycles", "Bo Kim")
    assert _checks(conn, monkeypatch, {"1": GOLD}, {"1": GOLD, "7": lee, "8": kim}, {"1": GOLD, "7": kim, "8": lee}) == [
        [], [lee[0], kim[0]], []]
    assert json.loads(db.get_paper(conn, "/publ/work7")["authors"]) == ["Bo Kim"]
    assert json.loads(db.get_paper(conn, "/publ/work8")["authors"]) == ["Anna Lee"]


def test_new_papers_with_a_shared_title_are_kept_when_the_authors_differ(conn, monkeypatch) -> None:
    monkeypatch.setattr(config, "MIN_LIST_RATIO", 0)
    use_client(monkeypatch, FakeClient([_paper("1", *GOLD), _paper("7", "Credit cycles", "Anna Lee")]))
    pipeline.run_check(conn, trigger="baseline")
    use_client(monkeypatch, FakeClient([_paper("1", *GOLD), _paper("8", "Credit cycles", "Cara Wu"),
                                        _paper("9", "Credit cycles", "Bo Kim")], {
        "/publ/work8": PaperDetail(abstract="Text of Credit cycles."),
        "/publ/work9": PaperDetail(abstract="Text of Credit cycles."),
    }))
    result = pipeline.run_check(conn)
    assert result.status == "ok" and sorted(result.new_paths) == ["/publ/work8", "/publ/work9"]
    assert result.left_out == []


def test_two_new_listings_with_a_vanished_title_are_held(conn, monkeypatch) -> None:
    """原来那篇从列表消失，作者又没读到，两条新记录标题相同：两条都先不收，免得寄重、网站上出现两份。"""
    monkeypatch.setattr(config, "MIN_LIST_RATIO", 0)
    use_client(monkeypatch, FakeClient([_paper("1", *GOLD), _paper("7", "Credit cycles")]))
    pipeline.run_check(conn, trigger="baseline")
    use_client(monkeypatch, FakeClient([_paper("1", *GOLD), _paper("8", "Credit cycles", "Anna Lee"),
                                        _paper("9", "Credit cycles", "Bo Kim")]))
    result = pipeline.run_check(conn)
    assert result.status == "ok" and result.new_paths == []
    assert result.left_out == ["Two listing entries share the title of /publ/work7; both were left out until they can be told apart"]
    assert db.get_paper(conn, "/publ/work7")["title"] == "Credit cycles"
    assert db.get_paper(conn, "/publ/work8") is None and db.get_paper(conn, "/publ/work9") is None


def test_unread_authors_hold_a_reused_number_when_the_old_title_is_shared(conn, monkeypatch) -> None:
    """作者没读到时，刊号被换上新标题、旧标题又出现在两条记录上：旧论文留着，三条都先不收。"""
    monkeypatch.setattr(config, "MIN_LIST_RATIO", 0)
    old = PaperStub("/publ/work7", "7", "Credit cycles", [], "2026-07-16", "https://www.bis.org/publ/work7.htm")
    use_client(monkeypatch, FakeClient([_paper("1", *GOLD), old]))
    pipeline.run_check(conn, trigger="baseline")
    use_client(monkeypatch, FakeClient([
        _paper("1", *GOLD),
        PaperStub("/publ/work7", "7", "Inflation in small economies", ["Bo Kim"], "2026-07-16"),
        _paper("8", "Credit cycles", "Anna Lee"),
        _paper("9", "Credit cycles", "Bo Kim"),
    ]))
    result = pipeline.run_check(conn)
    assert result.status == "ok" and result.new_paths == []
    assert db.get_paper(conn, "/publ/work7")["title"] == "Credit cycles"
    assert db.get_paper(conn, "/publ/work8") is None and db.get_paper(conn, "/publ/work9") is None


def test_unread_authors_hold_a_shared_title_on_the_same_page(conn, monkeypatch) -> None:
    """作者没读到，刊号和标题都没变，同一标题又出现在新刊号上：先不改库里那篇，也不把新刊号当新论文。"""
    monkeypatch.setattr(config, "MIN_LIST_RATIO", 0)
    use_client(monkeypatch, FakeClient([_paper("1", *GOLD), _paper("7", "Credit cycles")]))
    pipeline.run_check(conn, trigger="baseline")
    use_client(monkeypatch, FakeClient([
        _paper("1", *GOLD), _paper("7", "Credit cycles", "Bo Kim"), _paper("8", "Credit cycles", "Anna Lee"),
    ]))
    result = pipeline.run_check(conn)
    assert result.status == "ok" and result.new_paths == []
    assert json.loads(db.get_paper(conn, "/publ/work7")["authors"]) == []
    assert db.get_paper(conn, "/publ/work8") is None


def test_a_held_paper_is_not_filled_from_the_reused_page(conn, monkeypatch) -> None:
    """先不收的那次检查，不能再按旧刊号去抓现在那一页，否则旧论文会写上别人的作者和摘要。"""
    monkeypatch.setattr(config, "MIN_LIST_RATIO", 0)
    monkeypatch.setattr(config, "RETRY_REPORTED", 20)
    gold = _paper("1", *GOLD)
    use_client(monkeypatch, FakeClient([gold]))
    pipeline.run_check(conn, trigger="baseline")
    use_client(monkeypatch, FakeClient([gold, _paper("7", "Credit cycles")], {
        "/publ/work7": PaperDetail(abstract="", authors=[]),
        "/publ/work1": PaperDetail(abstract="Gold.", authors=["Z. Ejemplo"]),
    }))
    pipeline.run_check(conn)
    conn.execute("UPDATE papers SET authors = '[]', abstract = '', detail_fetched = 0 WHERE path = '/publ/work7'")
    conn.commit()
    client = FakeClient([gold, _paper("7", "Credit cycles", "Bo Kim"), _paper("8", "Credit cycles", "Anna Lee")], {
        "/publ/work7": PaperDetail(abstract="Kim abstract about inflation.", authors=["Bo Kim"]),
        "/publ/work8": PaperDetail(abstract="Lee abstract.", authors=["Anna Lee"]),
    })
    use_client(monkeypatch, client)
    result = pipeline.run_check(conn)
    row = db.get_paper(conn, "/publ/work7")
    assert result.new_paths == [] and "/publ/work7" not in client.fetched
    assert json.loads(row["authors"]) == [] and row["abstract"] == ""
    assert db.get_paper(conn, "/publ/work8") is None


def test_two_parts_of_one_study_stay_apart() -> None:
    """上篇从列表里消失，下篇的标题改了标点：下篇还是下篇，不能被上篇认领。"""
    known = {f"/publ/work{n}": identity.Known(f"Credit cycles: part {part}", ["A. Lee"], f"https://www.bis.org/publications/{part}")
             for n, part in ((7, "one"), (8, "two"))}
    second = PaperStub("/publ/work8", "8", "Credit cycles, part two", ["A. Lee"], source_url="https://www.bis.org/publications/two-0")
    assert identity.alike(known["/publ/work7"].title, second.title)
    assert identity.match(known, {second.path: second}) == identity.Matches()


LIBRARY = {str(n): (f"{name} and {word} in the long run", f"{name[0]}. {word}") for n, (name, word) in enumerate(
    ((name, word) for name in ("Banks", "Firms", "States") for word in ("Rates", "Debt", "Trade", "Housing")), 1)}


@pytest.mark.parametrize("misread", [
    dict(title="Working paper", authors=["Bank for International Settlements"]),
    dict(title="New research"),                                             # 只有标题读错
    dict(title="New research", source_url="https://www.bis.org/publications/new"),
    lambda stub: _paper(str(int(stub.series) + 1), stub.title, *stub.authors),                  # 刊号读成了下一条的
])
def test_many_other_titles_at_once_are_a_layout_change(conn, monkeypatch, misread) -> None:
    """版面变了、标题或刊号读错时，什么都不能存：存下去就分不清哪段摘要是哪一篇的了。"""
    use_client(monkeypatch, FakeClient([_paper(n, *paper) for n, paper in LIBRARY.items()]))
    pipeline.run_check(conn, trigger="baseline")
    before = conn.execute("SELECT * FROM papers").fetchall()
    stubs = [_paper(n, *paper) for n, paper in LIBRARY.items()]
    stubs = [misread(stub) if callable(misread) else replace(stub, **misread) for stub in stubs]
    use_client(monkeypatch, FakeClient([*stubs, _paper("99", "Brand new", "N. Ew")]))
    result = pipeline.run_check(conn, trigger="test")
    assert result.status == "error" and "12 known papers suddenly have another number or title" in result.message
    assert conn.execute("SELECT * FROM papers").fetchall() == before

    monkeypatch.setattr(config, "MIN_LIST_RATIO", 0)            # 使用者看过了，确实都改了
    assert pipeline.run_check(conn, trigger="test").status == "ok"


def test_switch_to_new_bis_site_keeps_state_and_uses_new_urls(conn, monkeypatch) -> None:
    """2026-08 BIS 换新站：旧站时期入库的论文不能被当成新论文，地址要换成新站的。"""
    use_client(monkeypatch, FakeClient([make_stub("1369")]))   # 旧站列表，没有 source_url
    pipeline.run_check(conn, trigger="baseline")
    before = db.get_paper(conn, "/publ/work1369")
    assert before["abstract_url"] == "https://www.bis.org/publ/work1369.htm"

    new_site = "https://www.bis.org/publications/working-paper-{}-example"
    old = make_stub("1369")
    old.source_url = new_site.format(1369)
    fresh = make_stub("1370", "2026-11-13")
    fresh.source_url = new_site.format(1370)
    detail = PaperDetail(
        focus="Focus.", findings="Findings.", abstract="Abstract about FX swaps.",
        jel_codes=["F31"], pdf_pages=31, pdf_url=new_site.format(1370) + "-paper.pdf",
    )
    client = FakeClient([fresh, old], {"/publ/work1370": detail})
    use_client(monkeypatch, client)
    result = pipeline.run_check(conn, trigger="test", send_email=False)

    assert result.new_paths == ["/publ/work1370"], "只有真正的新论文进简报"
    assert client.sources == {"/publ/work1370": new_site.format(1370)}, "详情要从新站论文页抓"
    row = db.get_paper(conn, "/publ/work1370")
    assert row["abstract_url"] == new_site.format(1370)
    assert row["pdf_url"] == new_site.format(1370) + "-paper.pdf"

    kept = db.get_paper(conn, "/publ/work1369")
    assert kept["abstract_url"] == new_site.format(1369), "老论文的论文页地址跟着换成新站的"
    assert kept["reported_at"] == before["reported_at"]
    assert kept["pdf_url"] == before["pdf_url"], "没抓过新站论文页之前，PDF 地址保持原样"


def test_markdown_archive_written(conn, monkeypatch, tmp_path: Path) -> None:
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")
    use_client(monkeypatch, FakeClient([make_stub("1370", "2026-07-20"), make_stub("1369")]))
    result = pipeline.run_check(conn, trigger="test")

    archive = tmp_path / "archive"
    assert (archive / "README.md").exists()
    assert list((archive / "digests").glob("*.md")), "未写出简报归档"
    assert (archive / "papers" / "work1370.md").exists()
    assert Path(result.export_path).exists()


# ---------------------------------------------------------------- 旧站 PDF 地址刷新
def _legacy_then_new_site(conn, series: str, date: str) -> None:
    """模拟线上的老记录：旧站时期入库（PDF 是 /publ/workNNNN.pdf），之后论文页地址换成新站的。"""
    db.insert_stub(conn, make_stub(series, date), baseline=True)
    moved = make_stub(series, date)
    moved.source_url = f"https://www.bis.org/publications/working-paper-{series}-example"
    db.insert_stub(conn, moved, baseline=True)
    conn.commit()


def test_an_undelivered_digest_is_replaced_in_the_archive(conn, monkeypatch) -> None:
    """发信失败后每次重试都会写一份新的，归档里只该留下最后那份。"""
    digests = Path(config.EXPORT_DIR) / "digests"
    base = [make_stub("1369")]
    use_client(monkeypatch, FakeClient(base))
    pipeline.run_check(conn, trigger="baseline")
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    monkeypatch.setattr(pipeline.mailer, "send_digest", lambda papers, register: (False, "failed"))
    listing = [make_stub("1370", "2026-07-20"), *base]
    for week in range(3):
        if week == 2:                                   # 又来了一篇，前面那篇还没送出去
            listing.insert(0, make_stub("1371", "2026-07-21"))
        use_client(monkeypatch, FakeClient(listing))
        pipeline.run_check(conn, trigger="test")
    assert len(list(digests.iterdir())) == 1
    index = (Path(config.EXPORT_DIR) / "README.md").read_text(encoding="utf-8")
    assert index.count("](digests/") == 1 and f"](digests/{next(digests.iterdir()).name})" in index
    monkeypatch.setattr(pipeline.mailer, "send_digest", lambda papers, register: (True, "sent"))
    use_client(monkeypatch, FakeClient(listing))
    pipeline.run_check(conn, trigger="test")
    sent = next(digests.iterdir())
    assert "Paper 1370" in sent.read_text(encoding="utf-8") and "Paper 1371" in sent.read_text(encoding="utf-8")
    use_client(monkeypatch, FakeClient([make_stub("1372", "2026-07-22"), *listing]))
    pipeline.run_check(conn, trigger="test")
    assert sent.exists() and len(list(digests.iterdir())) == 2, "送出去的那份要留着"


@pytest.mark.parametrize("job", ["backfill_details", "refresh_pdf_links"])
def test_fetching_by_hand_updates_the_archive(conn, monkeypatch, job) -> None:
    legacy = PaperStub("/publ/work1370", "1370", "A new paper", ["A. Author"], "2026-07-20", "https://www.bis.org/publ/work1370.htm")
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")
    use_client(monkeypatch, FakeClient([legacy, make_stub("1369")], {legacy.path: PaperDetail()}))
    pipeline.run_check(conn, trigger="test")
    archived = Path(config.EXPORT_DIR) / "papers" / "work1370.md"
    assert "Findings text." not in archived.read_text(encoding="utf-8")
    found = PaperDetail(findings="Findings text.", abstract="Text.", pdf_url="https://www.bis.org/publications/1370.pdf")
    use_client(monkeypatch, FakeClient([], {legacy.path: found}))
    getattr(pipeline, job)(conn, 10)
    text = archived.read_text(encoding="utf-8")
    assert "Findings text." in text and found.pdf_url in text
    assert [p.name for p in archived.parent.iterdir()] == ["work1370.md"], "基线论文没有单篇归档"
    assert db.get_paper(conn, legacy.path)["tried_at"] == "", "抓到了就不算试过没成"


@pytest.mark.parametrize("job", ["backfill_details", "refresh_pdf_links"])
def test_papers_that_never_answer_do_not_block_the_queue(conn, monkeypatch, job) -> None:
    """每次只做一批：最新几篇总也抓不到时，要越过它们往下补。"""
    for n in range(1, 8):
        db.insert_stub(conn, PaperStub(f"/publ/work{n}", str(n), f"Paper {n}", ["A"], f"2020-01-0{n}", f"https://www.bis.org/publications/{n}"), baseline=True)
    conn.commit()
    clock = iter(f"2026-12-25T00:00:{second:02d}+00:00" for second in range(60))
    monkeypatch.setattr(db, "utcnow", lambda: next(clock))
    good = PaperDetail(abstract="Text.", pdf_url="https://www.bis.org/publications/x.pdf")
    client = FakeClient([], {f"/publ/work{n}": PaperDetail() if n > 4 else good for n in range(1, 8)})
    use_client(monkeypatch, client)
    for _batch in range(3):
        getattr(pipeline, job)(conn, 3)
    assert [path[-1] for path in client.fetched] == ["7", "6", "5", "4", "3", "2", "1", "7", "6"]


def test_refresh_pdf_links_fixes_legacy_urls_without_touching_abstracts(conn, monkeypatch) -> None:
    from app import summaries

    summaries.init(conn)
    for series, date in [("1360", "2026-05-01"), ("1369", "2026-07-16"), ("1368", "2026-07-10"),
                         ("1367", "2026-07-01"), ("1287", "2025-09-04")]:
        _legacy_then_new_site(conn, series, date)
    conn.execute("INSERT INTO summaries (series) VALUES ('1360')")   # 有中文总结的那篇
    old_detail = PaperDetail(abstract="Old abstract.", findings="Old findings.",
                             jel_codes=["F34 - International Lending"], pdf_pages=37)
    db.update_detail(conn, "/publ/work1369", old_detail)
    # WP1287：上一版刷新存进来的坏链接（BIS 页上挂的测试文件，标 0 页）
    db.update_detail(conn, "/publ/work1287", PaperDetail(abstract="Kept.", pdf_pages=0,
                     pdf_url="https://www.bis.org/publications/working-paper-4444-test-cloned.pdf"))
    # WP1323：新列表里没有了，论文页还是旧站地址（BIS 会把它跳到 WP1242）
    db.insert_stub(conn, make_stub("1323", "2026-01-20"), baseline=True)
    # 已经有新 PDF 的论文不在刷新范围内
    done = make_stub("1396", "2026-11-13")
    done.source_url = "https://www.bis.org/publications/working-paper-1396-example"
    db.insert_stub(conn, done, baseline=True)
    db.update_detail(conn, "/publ/work1396", PaperDetail(abstract="A.", pdf_url=done.source_url + ".pdf"))
    conn.commit()
    assert db.count_stale_pdf(conn) == 6

    def new_pdf(series: str) -> str:
        return f"https://www.bis.org/publications/working-paper-{series}-example-file.pdf"

    full = dict(focus="Focus.", findings="Findings.", abstract="New abstract.", jel_codes=["E52"])
    client = FakeClient([], {
        "/publ/work1360": PaperDetail(**full, pdf_pages=50, pdf_url=new_pdf("1360")),
        "/publ/work1369": PaperDetail(**full, pdf_pages=38, pdf_url=new_pdf("1369")),
        "/publ/work1368": PaperDetail(**full, pdf_pages=31, pdf_url=new_pdf("1368")),
        "/publ/work1367": PaperDetail(),                              # 论文页上没有 PDF 链接
        "/publ/work1287": PaperDetail(**full),                        # 坏链接被解析层拒收后没有 PDF
        "/publ/work1323": PaperDetail(moved_to="1242"),               # 旧地址跳到了别的论文
    })
    use_client(monkeypatch, client)

    pipeline.rescore(conn)
    before = dict(db.get_paper(conn, "/publ/work1369"))
    assert before["relevance"] > 0

    result = pipeline.refresh_pdf_links(conn, limit=10)

    assert result == {"refreshed": 3, "cleared": 2, "failed": 1, "remaining": 2}
    assert client.fetched == [
        "/publ/work1360",                      # 有中文总结的最先
        "/publ/work1369", "/publ/work1287",    # 其次是已抓过摘要的，按日期倒序
        "/publ/work1368", "/publ/work1367", "/publ/work1323",
    ]
    assert client.sources["/publ/work1369"].startswith("https://www.bis.org/publications/")
    assert client.sources["/publ/work1323"] == "https://www.bis.org/publ/work1323.htm"

    kept = db.get_paper(conn, "/publ/work1369")
    assert dict(kept) == {**before, "pdf_url": new_pdf("1369")}, "已抓过的只换 PDF 地址，摘要、JEL 和评分都不动"
    assert "F34 - International Lending" in kept["jel_codes"], "旧接口带释义的 JEL 保留"
    assert kept["pdf_pages"] == 37, "页数原来就有，不改"

    filled = db.get_paper(conn, "/publ/work1368")
    assert filled["detail_fetched"] == 1 and filled["abstract"] == "New abstract."
    assert filled["pdf_url"] == new_pdf("1368") and filled["pdf_pages"] == 31

    bogus = db.get_paper(conn, "/publ/work1287")
    assert bogus["pdf_url"] == "" and bogus["pdf_pages"] is None, "死链清掉，网页退回论文页"
    assert bogus["abstract"] == "Kept." and bogus["abstract_url"].endswith("1287-example")

    moved = db.get_paper(conn, "/publ/work1323")
    assert moved["abstract_url"] == "" and moved["pdf_url"] == "", "不能让人点进别的论文"

    assert db.get_paper(conn, "/publ/work1367")["pdf_url"].endswith("/publ/work1367.pdf")
    assert db.get_paper(conn, "/publ/work1360")["reported_at"], "刷新不改报告状态"
    assert "/publ/work1396" not in client.fetched


@pytest.mark.parametrize("job", [pipeline.backfill_details, pipeline.refresh_pdf_links])
def test_fetching_by_hand_stops_when_the_weekly_check_starts(conn, monkeypatch, job) -> None:
    """检查不能等：外部代发拿到 409 的话，那一期就发不出去。"""
    whole = PaperDetail(abstract="A.", pdf_url="https://www.bis.org/publications/x.pdf")
    for series in ("1367", "1368", "1369"):
        _legacy_then_new_site(conn, series, "2026-07-01")
    use_client(monkeypatch, client := FakeClient([], {f"/publ/work{n}": whole for n in (1367, 1368, 1369)}))
    answers = iter([False, True])
    job(conn, 10, lambda: next(answers))
    assert client.fetched == ["/publ/work1369"] and db.get_paper(conn, "/publ/work1369")["abstract"] == "A."
    job(conn, 10)
    assert client.fetched == ["/publ/work1369", "/publ/work1368", "/publ/work1367"]


@pytest.mark.parametrize("job", [pipeline.backfill_details, pipeline.refresh_pdf_links])
def test_fetching_by_hand_stops_when_bis_asks_for_a_pause(conn, monkeypatch, job) -> None:
    _legacy_then_new_site(conn, "1369", "2026-07-01")
    use_client(monkeypatch, client := FakeClient([]))
    client.stopped = "BIS asked for a pause of 3600 s"
    job(conn, 10)
    assert client.fetched == []


def test_a_page_with_only_a_pdf_link_does_not_count_as_an_abstract(conn, monkeypatch) -> None:
    """换 PDF 链接时碰到还没有正文的页面：链接照收，摘要仍然算没抓到，以后接着补。"""
    link = "https://www.bis.org/publications/working-paper-1369-example.pdf"
    _legacy_then_new_site(conn, "1369", "2026-07-01")
    use_client(monkeypatch, FakeClient([], {"/publ/work1369": PaperDetail(pdf_url=link, pdf_pages=12)}))
    assert pipeline.refresh_pdf_links(conn, 10)["refreshed"] == 1
    paper = db.get_paper(conn, "/publ/work1369")
    assert (paper["pdf_url"], paper["pdf_pages"], paper["detail_fetched"]) == (link, 12, 0)
    assert db.needs_detail(conn, 10) == ["/publ/work1369"] and db.needs_detail(conn, -1) == [], "SQLite 把负数当成不限"


def test_nothing_is_locked_while_waiting_for_bis(conn, monkeypatch) -> None:
    """一个请求可能拖几十秒。这期间握着写事务的话，网页和另一个进程只会看到 database is locked；
    进程被杀时，前面抓到的也全丢了。"""
    class Watcher(FakeClient):
        locked: list[bool] = []

        def fetch_list(self) -> list[PaperStub]:
            self.locked.append(conn.in_transaction)
            return super().fetch_list()

        def fetch_detail(self, path: str, source_url: str = "") -> PaperDetail:
            self.locked.append(conn.in_transaction)
            return super().fetch_detail(path, source_url)

    stubs = [make_stub(str(number)) for number in range(1369, 1360, -1)]
    # 页面上还没有正文的、BIS 跳到了别处的，走的是另外两条路
    no_text = {f"/publ/work{number}": PaperDetail(jel_codes=["E52"]) for number in (1368, 1367)}
    moved = {f"/publ/work{number}": PaperDetail(moved_to="1242") for number in (1366, 1365)}
    use_client(monkeypatch, Watcher(stubs[3:]))
    pipeline.run_check(conn)
    use_client(monkeypatch, Watcher(stubs, no_text))
    assert pipeline.run_check(conn).new_count == 3
    use_client(monkeypatch, Watcher(stubs, moved))
    assert pipeline.run_check(conn).new_count == 0
    assert db.get_paper(conn, "/publ/work1367")["abstract"], "这次补上了那两篇的摘要"
    assert pipeline.backfill_details(conn, 10) == 4, "六篇旧论文里有两篇拿不到"
    conn.execute("UPDATE papers SET pdf_url = 'https://www.bis.org/publ/work' || series || '.pdf'")
    conn.commit()
    assert pipeline.refresh_pdf_links(conn, 10)["cleared"] == 2
    assert len(Watcher.locked) > 20 and not any(Watcher.locked)


@pytest.mark.parametrize("result, english, chinese", [
    (pipeline.RunResult(status="busy"), "A check is already running.", "已有一次检查正在运行，本次跳过。"),
    (pipeline.RunResult(new_count=2), "Found 2 new papers. (delivery unconfirmed; it will be retried at the next check)",
     "发现 2 篇新论文。（尚未确认送达，下次运行会重试）"),
    (pipeline.RunResult(new_count=1, delivered=True), "Found 1 new paper.", "发现 1 篇新论文。"),
    (pipeline.RunResult(left_out=["One", "Two"]), "No new papers found. Left out: One; Two", "本次检查未发现新论文。没有收：One; Two"),
])
def test_what_a_check_says_about_itself(result, english, chinese, lang) -> None:
    assert result.message == lang(english, chinese)


def test_refresh_pdf_links_is_a_no_op_when_nothing_is_stale(conn, monkeypatch) -> None:
    client = FakeClient([])
    use_client(monkeypatch, client)
    assert pipeline.refresh_pdf_links(conn, limit=10) == {
        "refreshed": 0, "cleared": 0, "failed": 0, "remaining": 0
    }
    assert client.fetched == []


def test_a_check_that_dies_while_mailing_leaves_no_second_digest(conn, monkeypatch) -> None:
    """连邮件服务器可能要几分钟，这时被重启的话，重来的那次要换掉这一份，而不是再写一份。"""
    use_client(monkeypatch, FakeClient([make_stub("1369")]))
    pipeline.run_check(conn, trigger="baseline")
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    use_client(monkeypatch, FakeClient([make_stub("1369"), make_stub("1370")]))
    minute = iter(datetime(2026, 12, 25, 9, n, tzinfo=timezone.utc) for n in range(100))
    monkeypatch.setattr(pipeline.exporter.render, "now_local", lambda: next(minute))

    def killed(papers, register):
        raise KeyboardInterrupt

    for send in (killed, lambda papers, register: (register(), (True, "sent"))[1]):
        monkeypatch.setattr(pipeline.mailer, "send_digest", send)
        try:
            pipeline.run_check(conn, trigger="test")
        except KeyboardInterrupt:
            conn.rollback()
        assert len(list((Path(config.EXPORT_DIR) / "digests").glob("*.md"))) == 1
