"""启动自检测试。

2026-11 起服务开了闲置休眠，每周一由 GitHub Actions 的 prepare-digest 请求叫醒。
外部代发模式下启动时若再补跑一次检查，就会先抢到锁，让那次请求回 409。
"""
from __future__ import annotations

import re
import sqlite3
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import apscheduler.schedulers.base
import pytest

from app import config, db, mailer, main, pipeline, scheduler
from app.bis import PaperStub


@pytest.fixture
def calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    recorded: list[str] = []
    monkeypatch.setattr(scheduler, "run_locked", lambda trigger, **_: recorded.append(trigger) or pipeline.RunResult())
    with db.session() as conn:
        db.init(conn)
    return recorded


def _seed_with_last_run(days_ago: int) -> None:
    started = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(timespec="seconds")
    with db.session() as conn:
        db.insert_stub(conn, PaperStub("/publ/work1369", "1369", "Paper"), baseline=True)
        conn.execute(
            "INSERT INTO runs (trigger, started_at, status) VALUES ('test', ?, 'ok')", (started,)
        )
        conn.commit()


def test_empty_database_is_seeded_even_in_external_mode(calls, monkeypatch) -> None:
    monkeypatch.setattr(config, "EXTERNAL_MAILER", True)
    main._startup_check()
    assert calls == ["startup-baseline"]


def test_external_mode_does_not_catch_up_on_wake(calls, monkeypatch) -> None:
    monkeypatch.setattr(config, "EXTERNAL_MAILER", True)
    _seed_with_last_run(days_ago=7)
    main._startup_check()
    assert calls == [], "外部代发模式下由 Actions 触发检查，启动补跑会和它抢锁"


def test_in_process_mode_still_catches_up(calls, monkeypatch) -> None:
    monkeypatch.setattr(config, "EXTERNAL_MAILER", False)
    _seed_with_last_run(days_ago=7)
    main._startup_check()
    assert calls == ["startup-catchup"]


@pytest.mark.parametrize("runs, waiting, mail, expected", [
    # 定时点在两小时前。runs 是（几分钟前开始的检查，它的结果）
    ([(60, "ok")], False, True, []), ([(60, "ok")], True, False, []),
    ([(60, "ok")], True, True, ["startup-catchup"]),                    # 查过了，简报没发出去（或者只是干跑）
    ([(180, "ok")], False, True, ["startup-catchup"]),                  # 那个时刻服务没开着
    ([(180, "ok"), (100, "error")], False, True, ["startup-catchup"]),
    ([(180, "ok"), (100, "interrupted")], False, True, ["startup-catchup"]),
    ([(180, "ok"), (20, "error")], False, True, 40), ([(180, "ok"), (20, "interrupted")], False, True, 40),
    ([(20, "error"), (10, "ok")], False, True, []),
])
def test_a_weekly_check_that_did_not_succeed_is_made_up_for(calls, monkeypatch, runs, waiting, mail, expected) -> None:
    """重启前只看「24 小时内查过没有」：失败的、被打断的、没发出去的也算查过，那一期就晚了整整一周。"""
    now = datetime.now(timezone.utc)
    due = now - timedelta(hours=2)
    for name, value in (("TIMEZONE", "UTC"), ("CRON_DAY_OF_WEEK", due.strftime("%a").lower()), ("CRON_HOUR", due.hour),
                        ("CRON_MINUTE", due.minute), ("EXTERNAL_MAILER", False), ("EMAIL_ENABLED", mail)):
        monkeypatch.setattr(config, name, value)
    with db.session() as conn:
        db.insert_stub(conn, PaperStub("/publ/work1370", "1370", "Paper"), baseline=not waiting)
        for ago, status in runs:
            at = (now - timedelta(minutes=ago)).isoformat(timespec="seconds")
            conn.execute("INSERT INTO runs (trigger, started_at, finished_at, status) VALUES ('test', ?, ?, ?)", (at, at, status))
    running = scheduler.start()
    try:
        main._startup_check()
        job = running.get_job("retry-bis-check")
        if isinstance(expected, int):
            assert calls == [] and round((job.next_run_time - now).total_seconds() / 60) == expected, "刚失败过的不马上再抓一遍"
            assert job.args == (0, "startup-catchup")
        else:
            assert calls == expected and job is None
    finally:
        scheduler.shutdown()


@pytest.mark.parametrize("wanted, status, tried", [(True, "failed: X", True), (True, "sent to 1 recipient", False), (False, "failed: X", False)])
def test_a_notice_that_was_not_sent_is_tried_after_a_restart(calls, monkeypatch, wanted, status, tried) -> None:
    monkeypatch.setattr(config, "EXTERNAL_MAILER", False)
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    monkeypatch.setattr(config, "MAIL_ON_EMPTY", wanted)
    with db.session() as conn:
        db.insert_stub(conn, PaperStub("/publ/work1369", "1369", "Paper"), baseline=True)
        db.finish_run(conn, db.start_run(conn, "schedule"), status="ok", email_status=status)
    main._startup_check()
    assert calls == ["startup-catchup"] * tried


@pytest.mark.parametrize("external", [False, True])
def test_a_failed_first_check_is_tried_again(calls, monkeypatch, external) -> None:
    """第一次部署时 BIS 正好打不开：基线拖到下周一才建，这中间发布的论文就都算旧的，再也不会报告。"""
    monkeypatch.setattr(config, "EXTERNAL_MAILER", external)
    monkeypatch.setattr(scheduler, "run_locked", lambda trigger: calls.append(trigger) or pipeline.RunResult(status="error"))
    running = scheduler.start()
    try:
        main._startup_check()
        retry = running.get_job("retry-bis-check")
        assert calls == ["startup-baseline"] and retry.args == (1, "startup-baseline")
        with db.session() as conn:
            db.insert_stub(conn, PaperStub("/publ/work1369", "1369", "Paper"), baseline=True)
        retry.func(*retry.args)
        assert calls[1:] == ([] if external else ["retry"]), "外部代发的请求先建好了基线，就不要再去占着锁"
    finally:
        scheduler.shutdown()


def _fires(zone: str, day: str, hour: int, minute: int, now: datetime) -> list[datetime]:
    """照 APScheduler 的做法取某一刻该跑几次：Job._get_run_times 里的循环，多数五次就停。"""
    trigger = scheduler._Weekly(day_of_week=day, hour=hour, minute=minute, timezone=zone)
    now = now.astimezone(ZoneInfo(zone))
    found: list[datetime] = []
    when = trigger.get_next_fire_time(None, now - timedelta(hours=5))
    while when and when <= now and len(found) < 5:
        found.append(when)
        when = trigger.get_next_fire_time(when, now)
    assert when > now or len(found) == 5
    return found


@pytest.mark.parametrize("zone, day, hour, minute, at", [
    ("Europe/Berlin", "sun", 2, 0, "2026-10-25T00:00"), ("Europe/Berlin", "sun", 2, 30, "2026-10-25T00:30"),
    ("Europe/London", "*", 1, 0, "2026-10-25T00:00"), ("America/New_York", "sun", 1, 0, "2026-11-01T05:00"),
    ("Europe/Berlin", "sun", 3, 0, "2026-10-25T02:00"), ("Asia/Shanghai", "mon", 9, 0, "2026-10-26T01:00"),
])
def test_the_hour_that_comes_twice_does_not_stop_the_site(zone, day, hour, minute, at) -> None:
    """秋天拨回时钟的那晚，APScheduler 会陷入死循环，整个网站都不再响应，直到那一小时过去、再重启。"""
    first = datetime.fromisoformat(at).replace(tzinfo=timezone.utc)
    for late in (timedelta(0), timedelta(milliseconds=50)):
        assert _fires(zone, day, hour, minute, first + late) == [first]
        assert _fires(zone, day, hour, minute, first + timedelta(hours=1) + late) == [first], "同一个钟点第二次到来时不再查一遍"


def test_the_weekly_time_follows_the_local_clock() -> None:
    trigger = scheduler._Weekly(day_of_week="mon", hour=9, minute=0, timezone="Europe/Berlin")
    when, seen = datetime(2026, 3, 16, tzinfo=timezone.utc), []
    for _week in range(4):
        when = trigger.get_next_fire_time(None, when + timedelta(seconds=1))
        seen.append(when.isoformat())
    assert seen == ["2026-03-16T08:00:00+00:00", "2026-03-23T08:00:00+00:00", "2026-03-30T07:00:00+00:00", "2026-04-06T07:00:00+00:00"]


@pytest.fixture
def clock(monkeypatch) -> list[datetime]:
    """APScheduler 看到的时间：第一项是现在几点，改它就是拨钟。"""
    hands = [datetime.now(timezone.utc)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None) -> datetime:
            return hands[0].astimezone(tz)

    monkeypatch.setattr(apscheduler.schedulers.base, "datetime", Clock)
    monkeypatch.setattr(config, "EXTERNAL_MAILER", False)
    return hands


@pytest.mark.parametrize("now, due", [
    ("2026-03-28T12:00", "2026-03-30T07:00"),           # 春天：那周末把钟拨快一小时
    ("2026-10-25T00:30", "2026-10-25T01:30"),           # 秋天：两个都是当地的 2:30，隔着整整一小时
])
def test_the_timer_waits_the_right_time_when_the_clocks_change(clock, monkeypatch, now, due) -> None:
    now, due = (datetime.fromisoformat(text).replace(tzinfo=timezone.utc) for text in (now, due))
    clock[0] = now
    monkeypatch.setattr(config, "TIMEZONE", "Europe/Berlin")
    running = scheduler.start()
    try:
        scheduler._try_at(due, 1, "schedule")
        assert running._process_jobs() == (due - now).total_seconds()
    finally:
        scheduler.shutdown()


def test_a_check_missed_during_sleep_starts_soon_after_waking(clock, monkeypatch) -> None:
    """电脑合着盖子的几小时，定时器不知道已经过去了。"""
    started = threading.Event()
    monkeypatch.setattr(scheduler, "_job", started.set)
    monkeypatch.setattr(scheduler, "_LOOK_EVERY", 0.05)
    scheduler.start()
    try:
        assert not started.wait(0.3)
        clock[0] += timedelta(days=8)
        assert started.wait(5)
    finally:
        scheduler.shutdown()


def test_a_check_missed_while_the_computer_slept_still_runs(monkeypatch) -> None:
    monkeypatch.setattr(config, "EXTERNAL_MAILER", False)
    running = scheduler.start()
    try:
        weekly = running.get_job("weekly-bis-check")
        assert weekly.misfire_grace_time is None and weekly.coalesce, "睡过了头也要跑，但只跑一次"
        assert scheduler.last_due(datetime.now(timezone.utc)) == weekly.next_run_time - timedelta(days=7)
    finally:
        scheduler.shutdown()


def test_the_last_weekly_time_is_found_all_week(monkeypatch) -> None:
    """往回看得不够久的话，周日启动就不知道周一那次错过了。"""
    for name, value in (("TIMEZONE", "UTC"), ("CRON_DAY_OF_WEEK", "mon"), ("CRON_HOUR", 9), ("CRON_MINUTE", 0)):
        monkeypatch.setattr(config, name, value)
    monday = datetime(2026, 12, 21, 9, tzinfo=timezone.utc)
    for hours in range(0, 7 * 24, 9):
        assert scheduler.last_due(monday + timedelta(hours=hours)) == monday, hours
    assert scheduler.last_due(monday - timedelta(seconds=1)) == monday - timedelta(days=7)


def test_the_next_check_in_words(monkeypatch, lang) -> None:
    monkeypatch.setattr(config, "EXTERNAL_MAILER", False)
    assert scheduler.next_run_time() == lang("Not started", "未启动")
    running = scheduler.start()
    try:
        assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d \S+", scheduler.next_run_time())
        running.remove_all_jobs()
        assert scheduler.next_run_time() == lang("Not scheduled", "未排程")
        monkeypatch.setattr(config, "EXTERNAL_MAILER", True)
        assert "GitHub Actions" in scheduler.next_run_time()
    finally:
        scheduler.shutdown()


def test_stopping_waits_for_a_running_check_but_not_forever(caplog) -> None:
    """不等的话，信发出去了、库里还没记上就被停掉。"""
    late = "still running"
    try:
        for check_takes, timeout, given_up in ((0.5, 20, False), (10, 0.3, True)):
            scheduler._running.set()
            done = threading.Timer(check_takes, scheduler._running.clear)
            done.start()
            scheduler.shutdown(timeout=timeout)
            assert scheduler._running.is_set() is given_up and (late in caplog.text) is given_up
    finally:
        done.cancel()
        scheduler._running.clear()


def test_the_service_waits_for_a_check_when_it_is_stopped(calls, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setattr(scheduler, "shutdown", lambda: calls.append("shutdown"))
    monkeypatch.setattr(scheduler, "start", lambda on_startup: None)
    with TestClient(main.app):
        assert calls == []
    assert calls == ["shutdown"]


def test_every_check_logs_its_result(tmp_path, monkeypatch, caplog, lang) -> None:
    """首次部署的人盯着日志看，得知道检查跑完了没有、结果如何；以前只有定时触发的才写。"""
    from app import pipeline

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    results = [pipeline.RunResult(is_baseline=True, listed_count=1406), pipeline.RunResult(status="error", error="no answer")]
    monkeypatch.setattr(pipeline, "run_check", lambda conn, **_kwargs: results.pop(0))
    filled: list[int] = []
    monkeypatch.setattr(pipeline, "backfill_details", lambda conn, limit: filled.append(limit))
    monkeypatch.setattr(config, "BACKFILL_RECENT", 12)
    with caplog.at_level("INFO"):
        scheduler.run_locked("startup-baseline")
        scheduler.run_locked("manual")
    assert filled == [12], "只有建完基线才接着补最近几篇的摘要"
    assert lang("Check finished (startup-baseline): Baseline complete: 1406 existing papers",
                "检查结束（startup-baseline）：") in caplog.text
    assert lang("Check finished (manual): Check failed: no answer", "检查结束（manual）：") in caplog.text


def test_a_failed_weekly_check_is_tried_again_the_same_day(monkeypatch, caplog) -> None:
    """BIS 或邮件服务器一时打不开，不该让这期简报晚整整一周。"""
    from app import pipeline

    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    monkeypatch.setattr(config, "EXTERNAL_MAILER", False)
    failed = pipeline.RunResult(status="error", error="no answer")
    unsent = pipeline.RunResult(new_count=2, delivered=False)
    sent = pipeline.RunResult(new_count=2, delivered=True)
    triggers: list[str] = []
    results: list[pipeline.RunResult] = []
    monkeypatch.setattr(scheduler, "run_locked", lambda trigger: triggers.append(trigger) or results.pop(0))
    running = scheduler.start()
    try:
        weekly = scheduler.next_run_time()

        def waiting() -> tuple[float, list] | None:
            job = running.get_job("retry-bis-check")
            return job and (round((job.next_run_time - datetime.now(timezone.utc)).total_seconds() / 3600, 1), list(job.args))

        results[:] = [sent, pipeline.RunResult(), unsent, failed]
        scheduler._job()
        scheduler._job()
        assert waiting() is None and scheduler.next_run_time() == weekly, "成功了、或者没有新论文，都不用再试"
        scheduler._job()
        assert waiting() == (1.0, [1, "schedule"]) and scheduler.next_run_time() != weekly, "首页的下次检查要显示重试的时间"
        scheduler._job(1)
        assert waiting() == (3.0, [2, "schedule"])
        assert running.get_job("retry-bis-check").misfire_grace_time is None, "主机睡过了点，重试也不能丢"
        results[:] = [failed, failed, pipeline.RunResult(notice_failed=True)]
        scheduler._job(2)
        assert waiting() == (8.0, [3, "schedule"])
        running.remove_job("retry-bis-check")
        scheduler._job(3)
        assert waiting() is None and "failed 4 times" in caplog.text, "试够了就等下一周，不会没完没了"
        assert triggers == ["schedule"] * 3 + ["retry"] * 3
        scheduler._job()
        assert waiting() == (1.0, [1, "schedule"]), "“没有新论文”的通知没发出去，也要再试"
        running.remove_job("retry-bis-check")

        results[:] = [pipeline.RunResult(status="busy")]
        scheduler._job()
        assert waiting() == (1.0, [1, "schedule"]), "手动检查正占着，也要再来一次：那次可能是不发信的"
        running.remove_job("retry-bis-check")

        monkeypatch.setattr(config, "EMAIL_ENABLED", False)
        results[:] = [unsent]
        scheduler._job()
        assert waiting() is None, "没配邮箱时没有信可补"
    finally:
        scheduler.shutdown()


def test_a_check_that_crashes_is_tried_again_too(monkeypatch, caplog) -> None:
    """例如数据库正被备份程序锁着。异常漏出去的话，当天就不会再试。"""
    monkeypatch.setattr(config, "EXTERNAL_MAILER", False)

    def locked(trigger: str) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(scheduler, "run_locked", locked)
    running = scheduler.start()
    try:
        scheduler._job()
        assert running.get_job("retry-bis-check").args == (1, "schedule")
        assert "database is locked" in caplog.text
    finally:
        scheduler.shutdown()


@pytest.mark.parametrize("missing, user, enabled, level, text", [
    (["MAIL_TO"], "me@example.org", False, "ERROR", "MAIL_TO is not set, so digests cannot be sent"),
    ([], "", False, "INFO", "Email is off"),
    ([], "me@example.org", True, "INFO", "Email is on"),
])
def test_the_log_says_whether_mail_will_be_sent(tmp_path, monkeypatch, caplog, missing, user, enabled, level, text) -> None:
    from fastapi.testclient import TestClient

    from app.main import app

    for name, value in (("DATA_DIR", tmp_path), ("DB_PATH", tmp_path / "t.db"), ("RUN_ON_STARTUP", False), ("MAIL_MISSING", missing),
                        ("SMTP_USER", user), ("EMAIL_ENABLED", enabled)):
        monkeypatch.setattr(config, name, value)
    with caplog.at_level("INFO"), TestClient(app):
        pass
    assert [r.levelname for r in caplog.records if text in r.getMessage()] == [level]


def test_a_start_repairs_old_records_and_names_a_recipient_that_is_no_address(tmp_path, monkeypatch, caplog) -> None:
    from fastapi.testclient import TestClient

    for name, value in (("DATA_DIR", tmp_path), ("DB_PATH", tmp_path / "t.db"), ("RUN_ON_STARTUP", False),
                        ("MAIL_TO", ["Jane <jane@example.org>", "bob@example.org/carol@example.org"])):
        monkeypatch.setattr(config, name, value)
    with db.session() as conn:
        db.init(conn)
        db.insert_stub(conn, PaperStub("/publ/work162", "162", "Paper"), baseline=False)
        conn.execute("UPDATE papers SET detail_fetched = 1, abstract = 'Abstract of BIS Working Papers No. 162'")
    with TestClient(main.app):
        pass
    with db.session() as conn:
        assert tuple(conn.execute("SELECT abstract, detail_fetched FROM papers").fetchone()) == ("", 0), "占位句不是摘要"
    odd = [r.getMessage() for r in caplog.records if "This is not one address" in r.getMessage()]
    assert len(odd) == 1 and "bob@" not in odd[0] and "jane" not in odd[0].lower(), "日志里的地址要打码"
    monkeypatch.setattr(config, "MAIL_TO", ["a@example.org", "<b@example.org>", '"Doe, Jane" <jane@example.org>', "李四 <li@例子.中国>"])
    assert mailer.odd_recipient() == ""
    for entry in ("bob", "a@b@example.org", "Jane <jane>", "a@example.org b@example.org", "@example.org"):
        monkeypatch.setattr(config, "MAIL_TO", ["a@example.org", entry])
        assert entry in mailer.odd_recipient(), entry


def test_a_missing_data_folder_stops_the_start_only_where_a_volume_is_expected(tmp_path, monkeypatch) -> None:
    """卷没挂上时若悄悄用临时目录，每次重启都从头建基线，这中间的论文谁也不会知道。"""
    from fastapi.testclient import TestClient

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "volume")
    monkeypatch.setattr(config, "STRICT_DATA_DIR", True)
    with pytest.raises(RuntimeError, match="does not exist"), TestClient(main.app):
        pass
    monkeypatch.setattr(config, "STRICT_DATA_DIR", False)
    main._verify_data_dir()
    assert (tmp_path / "volume").is_dir() and not list((tmp_path / "volume").iterdir()), "试写的文件不留下"


def test_an_error_in_the_startup_check_does_not_stop_the_site(monkeypatch, caplog) -> None:
    def broken() -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(scheduler, "catch_up", broken)
    main._startup_check()
    assert "disk I/O error" in caplog.text


@pytest.fixture
def service(tmp_path, monkeypatch):
    """启动并关掉一次服务，返回启动时做的事。定时器和补查都不要。"""
    from fastapi.testclient import TestClient

    monkeypatch.setattr(config, "STRICT_DATA_DIR", False)
    monkeypatch.setattr(config, "RUN_ON_STARTUP", False)
    monkeypatch.setattr(main, "_WAIT_FOR_OTHER_COPY", 0.2)
    return lambda: TestClient(main.app)


@pytest.mark.skipif(sys.platform == "win32", reason="no file locks")
def test_a_second_copy_does_not_touch_the_running_one(service, tmp_path, caplog) -> None:
    """头一个正在寄信。第二个一对账，就会把那几篇标成已送达；那封信要是没寄成，它们就再也不会寄了。"""
    with db.session() as conn:
        db.insert_stub(conn, PaperStub("/publ/work1370", "1370", "Paper"), baseline=False)
        db.open_delivery(conn, 1, ["/publ/work1370"])
    with (tmp_path / ".lock").open("a") as other:
        main.fcntl.flock(other, main.fcntl.LOCK_EX)
        with pytest.raises(RuntimeError, match="Another copy of this service"), service():
            pass
    assert "waiting for it to stop" in caplog.text
    with db.session() as conn:
        assert [row["series"] for row in db.unreported(conn)] == ["1370"] and len(db.stuck_deliveries(conn)) == 1
    with service() as client:
        assert client.get("/healthz").status_code == 200, "头一个退出之后就能启动"
        with (tmp_path / ".lock").open("a") as third, pytest.raises(BlockingIOError):
            main.fcntl.flock(third, main.fcntl.LOCK_EX | main.fcntl.LOCK_NB)
    with service():
        pass


@pytest.mark.skipif(sys.platform == "win32", reason="no file locks")
def test_a_copy_that_is_still_checking_keeps_the_folder(service, tmp_path, monkeypatch) -> None:
    """按了 Ctrl+C 之后，定时触发的检查会先做完。这期间新起的进程不能动它的库。"""
    with monkeypatch.context() as patch, service():
        patch.setattr(scheduler, "shutdown", lambda: None)
        patch.setattr(scheduler, "is_running", lambda: True)
    with (tmp_path / ".lock").open("a") as other, pytest.raises(BlockingIOError):
        main.fcntl.flock(other, main.fcntl.LOCK_EX | main.fcntl.LOCK_NB)
    main.app.state.lock.close()


@pytest.mark.parametrize("without", ["fcntl", "locks"])
def test_the_service_starts_where_folders_cannot_be_locked(service, monkeypatch, caplog, without) -> None:
    def refuse(*_args):
        raise OSError(45, "Operation not supported")

    monkeypatch.setattr(main, "fcntl", None if without == "fcntl" else SimpleNamespace(flock=refuse, LOCK_EX=2, LOCK_NB=4))
    with service() as client:
        assert client.get("/healthz").status_code == 200
    assert ("cannot be locked" in caplog.text) is (without == "locks")


def test_texts_of_an_older_version_are_tidied_at_the_start(service) -> None:
    with db.session() as conn:
        db.insert_stub(conn, PaperStub("/publ/work249", "249", "Paper", teaser="An excerpt that stays the way it is stored."), baseline=True)
        conn.execute("UPDATE papers SET teaser = 'by Alain Chaboud, Benjamin Chiquoine, Erik Hjalmarsson and Mico Loretan'")
    with service():
        pass
    with db.session() as conn:
        assert db.get_paper(conn, "/publ/work249")["teaser"] == ""


@pytest.mark.parametrize("enabled, sender, reported", [(True, "", True), (True, "m@example.org", False), (False, "", False)])
def test_a_missing_sender_is_named_at_the_start(service, monkeypatch, caplog, enabled, sender, reported) -> None:
    """有些服务的登录名是 apikey：以前日志说「邮件已开启」，周一才发不出去。"""
    for name, value in (("SMTP_USER", "apikey"), ("MAIL_FROM", sender or "apikey"), ("EMAIL_ENABLED", enabled)):
        monkeypatch.setattr(config, name, value)
    with service():
        pass
    assert ("MAIL_FROM needs an address" in caplog.text) is reported
    assert reported or not [record for record in caplog.records if record.levelname == "ERROR"], "一切正常时不报错"


def test_a_data_folder_that_cannot_be_written_stops_the_start(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    main._verify_data_dir()
    assert list(tmp_path.iterdir()) == []
    monkeypatch.setattr(main.tempfile, "TemporaryFile", lambda dir: (_ for _ in ()).throw(PermissionError(13, "Permission denied")))
    with pytest.raises(RuntimeError, match="not writable"):
        main._verify_data_dir()


def test_two_processes_may_upgrade_the_same_database(tmp_path) -> None:
    """另一个进程在「看有哪些列」和「补列」之间抢先补上了：以前会报 duplicate column name，启动失败。"""
    class Slower(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.startswith("ALTER TABLE"):
                super().execute(sql, *args)
            return super().execute(sql, *args)

    path = tmp_path / "old.db"
    with sqlite3.connect(path) as store:
        store.execute("CREATE TABLE papers (path TEXT PRIMARY KEY, pub_date TEXT, reported_at TEXT, detail_fetched INTEGER)")
    store = sqlite3.connect(path, factory=Slower)
    store.row_factory = sqlite3.Row
    db.init(store)
    assert {"teaser", "topics", "parser"} <= {row["name"] for row in store.execute("PRAGMA table_info(papers)")}
    with pytest.raises(sqlite3.OperationalError):
        db.ensure_columns(store, "papers", {"broken": "TEXT PRIMARY KEY"})     # 别的错误照样报出来
