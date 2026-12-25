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
