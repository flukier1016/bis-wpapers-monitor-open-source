"""启动自检测试。

2026-11 起服务开了闲置休眠，每周一由 GitHub Actions 的 prepare-digest 请求叫醒。
外部代发模式下启动时若再补跑一次检查，就会先抢到锁，让那次请求回 409。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import config, db, main, scheduler
from app.bis import PaperStub


@pytest.fixture
def calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    recorded: list[str] = []
    monkeypatch.setattr(scheduler, "run_locked", lambda trigger, **_: recorded.append(trigger))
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


def test_every_check_logs_its_result(tmp_path, monkeypatch, caplog, lang) -> None:
    """首次部署的人盯着日志看，得知道检查跑完了没有、结果如何；以前只有定时触发的才写。"""
    from app import pipeline

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    results = [pipeline.RunResult(is_baseline=True, listed_count=1406), pipeline.RunResult(status="error", error="no answer")]
    monkeypatch.setattr(pipeline, "run_check", lambda conn, **_kwargs: results.pop(0))
    monkeypatch.setattr(pipeline, "backfill_details", lambda conn, limit: 0)
    with caplog.at_level("INFO"):
        scheduler.run_locked("startup-baseline")
        scheduler.run_locked("manual")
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
        assert waiting() == (1.0, [1]) and scheduler.next_run_time() != weekly, "首页的下次检查要显示重试的时间"
        scheduler._job(1)
        assert waiting() == (3.0, [2])
        running.remove_job("retry-bis-check")
        results[:] = [failed]
        scheduler._job(3)
        assert waiting() is None and "failed 4 times" in caplog.text, "试够了就等下一周，不会没完没了"
        assert triggers == ["schedule", "schedule", "schedule", "retry", "retry"]

        monkeypatch.setattr(config, "EMAIL_ENABLED", False)
        results[:] = [unsent]
        scheduler._job()
        assert waiting() is None, "没配邮箱时没有信可补"
    finally:
        scheduler.shutdown()
