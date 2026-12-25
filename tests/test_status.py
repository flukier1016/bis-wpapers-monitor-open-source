"""运行状态：公开页面不露邮箱，长期失败看得见，时间标明时区。"""
from __future__ import annotations

import html
import re
from datetime import datetime, timedelta, timezone

import pytest

from app import config, db, exporter, mailer, render

from test_pages import client  # noqa: F401


# ---------------------------------------------------------------- 邮箱不外露
def test_send_status_never_contains_addresses(monkeypatch, caplog) -> None:
    class Server:
        def send_message(self, msg): ...
        def quit(self): ...

    monkeypatch.setattr(config, "MAIL_TO", ["alice@example.org", "bob@example.org"])
    monkeypatch.setattr(mailer, "_connect_with_fallback", lambda: (Server(), False))
    with caplog.at_level("INFO"):
        assert mailer._send(mailer._build("s", "t", "<p>t</p>")) == (True, "sent to 2 recipients")

        def refuse():
            raise mailer.smtplib.SMTPRecipientsRefused({"alice@example.org": (550, b"No such user")})

        monkeypatch.setattr(mailer, "_connect_with_fallback", refuse)
        ok, status = mailer._send(mailer._build("s", "t", "<p>t</p>"))
    assert not ok and "SMTPRecipientsRefused" in status and "a***e@example.org" in status
    assert "alice@" not in status + caplog.text and "bob@" not in status + caplog.text


def test_runs_page_masks_addresses_stored_by_older_versions(client) -> None:  # noqa: F811
    with db.session() as store:
        run = db.start_run(store, "schedule")
        db.finish_run(store, run, status="ok", email_status="sent -> alice@example.org, bob@example.org")
    body = client.get("/runs").text
    assert "alice@" not in body and "bob@" not in body
    assert "a***e@example.org" in body


# ---------------------------------------------------------------- 长期失败要看得见
def _run_finished(days_ago: float, status: str = "ok", paths: tuple[str, ...] = ()) -> None:
    when = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(timespec="seconds")
    with db.session() as store:
        run = db.start_run(store, "schedule")
        db.finish_run(store, run, status=status, listed_count=1, new_count=len(paths), new_paths=paths)
        store.execute("UPDATE runs SET started_at = ?, finished_at = ? WHERE id = ?", (when, when, run))


def test_health_reports_a_monitor_that_stopped_working(client) -> None:  # noqa: F811
    assert client.get("/healthz").json()["last_success"] is None
    assert client.get("/healthz?strict=1").status_code == 503, "从没成功过"

    _run_finished(20)
    _run_finished(13, "error")
    _run_finished(6, "error")
    plain, strict = client.get("/healthz"), client.get("/healthz?strict=1")
    assert plain.status_code == 200, "部署平台的探活不能因为 BIS 出问题就重启容器"
    assert plain.json()["stale"] is True and plain.json()["days_since_success"] == 20
    assert strict.status_code == 503 and strict.json()["status"] == "stale"
    assert client.head("/healthz?strict=1").status_code == 503
    assert "No successful check for 20 days" in client.get("/").text

    _run_finished(1)
    assert client.get("/healthz?strict=1").status_code == 200
    assert "No successful check" not in client.get("/").text


def test_health_accepts_times_written_without_a_zone(client) -> None:  # noqa: F811
    """早期版本写的时间没有时区。/healthz 是部署平台的探活地址，不能因此 500。"""
    _run_finished(1)
    with db.session() as store:
        store.execute("UPDATE runs SET finished_at = substr(finished_at, 1, 19), started_at = substr(started_at, 1, 19)")
    assert client.get("/").status_code == 200
    health = client.get("/healthz?strict=1")
    assert (health.status_code, health.json()["days_since_success"]) == (200, 1)


@pytest.mark.parametrize("status, channel, hours, bad", [
    ("failed", "smtp", 0, True), ("sent", "smtp", 0, False), ("assumed_sent", "smtp", 0, False),
    ("sending", "external", 0, False), ("sending", "external", 2, True),
])
def test_undelivered_digest_is_visible(client, status, channel, hours, bad) -> None:  # noqa: F811
    """发信连续失败时检查本身是成功的，论文只是一周一周地留着没发。"""
    _run_finished(0)
    created = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    with db.session() as store:
        db.settle_delivery(store, db.open_delivery(store, 1, []), "failed")       # 更早的一次，不算数
        delivery = db.open_delivery(store, 1, ["/publ/work1366"], channel=channel)
        store.execute("UPDATE deliveries SET status = ?, created_at = ? WHERE id = ?", (status, created, delivery))
    strict = client.get("/healthz?strict=1")
    assert (strict.status_code, strict.json()["status"]) == ((503, "undelivered") if bad else (200, "ok"))
    assert client.get("/healthz").status_code == 200
    assert ("latest digest was not delivered" in client.get("/").text) is bad


def test_latest_digest_ignores_failed_checks(client) -> None:  # noqa: F811
    _run_finished(8, paths=("/publ/work1366",))
    _run_finished(1, status="error", paths=("/publ/work1369",))
    text = client.get("/digest/latest.md").text
    assert "Assessing the effects of recent provisioning rules" in text
    assert "1 new paper found" in text


def test_latest_digest_survives_a_quiet_week(client, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(config, "TIMEZONE", "Asia/Shanghai")
    assert "No digest yet" in client.get("/digest/latest.md").text
    _run_finished(8, paths=("/publ/work1366",))
    _run_finished(1)
    text = client.get("/digest/latest.md").text
    assert "Assessing the effects of recent provisioning rules" in text
    with db.session() as store:
        finished = store.execute("SELECT finished_at FROM runs ORDER BY id").fetchone()[0]
    assert render.local_time(finished) in text, "写那次检查的时间，不是打开网页的时间"


def test_times_are_shown_in_the_configured_zone(client, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(config, "TIMEZONE", "Asia/Shanghai")
    assert render.local_time("2026-12-25T01:30:00+00:00") == "2026-12-25 09:30"
    assert render.local_time("2026-12-25T01:30:00") == "2026-12-25 09:30", "早期没带时区的记录都是 UTC"
    assert (render.local_time(None), render.local_time("n/a")) == ("—", "n/a")
    with db.session() as store:
        run = db.start_run(store, "schedule")
        db.finish_run(store, run, status="ok")
        store.execute("UPDATE runs SET started_at = '2026-12-25T01:30:00+00:00' WHERE id = ?", (run,))
    for path in ("/", "/runs"):
        body = client.get(path).text
        assert "2026-12-25 09:30" in body and "(Asia/Shanghai)" in body


# ---------------------------------------------------------------- 归档
def test_two_digests_in_one_minute_do_not_overwrite_each_other(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config, "EXPORT_DIR", tmp_path)
    fixed = datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(render, "now_local", lambda: fixed)
    paper = {"series": "999", "title": "Old", "pub_date": "", "abstract_url": "https://www.bis.org/a"}
    first = exporter.write_digest([paper])
    second = exporter.write_digest([{**paper, "series": "1404", "title": "New"}])
    assert (first.name, second.name) == ("2026-12-25-0900.md", "2026-12-25-0900-2.md")
    assert "Old" in first.read_text(encoding="utf-8")
    index = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert index.index("work1404") < index.index("work999"), "按刊号数值倒序"
