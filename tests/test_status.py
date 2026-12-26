"""运行状态：公开页面不露邮箱，长期失败看得见，时间标明时区。"""
from __future__ import annotations

import html
import io
import json
import re
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException, Request

from app import config, db, exporter, mailer, main, render, scheduler

from test_pages import client  # noqa: F401


# ---------------------------------------------------------------- 邮箱不外露
def test_send_status_never_contains_addresses(monkeypatch, caplog) -> None:
    class Server:
        def send_message(self, msg): ...
        def quit(self): ...

    monkeypatch.setattr(config, "MAIL_TO", ["alice@example.org", "bob@example.org"])
    monkeypatch.setattr(mailer, "_connect_with_fallback", lambda: (Server(), False))
    with caplog.at_level("INFO"):
        assert mailer._send(mailer._build("s", "t", "<p>t</p>")) == mailer.Outcome(True, "sent to 2 recipients")

        def refuse():
            raise mailer.smtplib.SMTPRecipientsRefused({"alice@example.org": (550, b"No such user")})

        monkeypatch.setattr(mailer, "_connect_with_fallback", refuse)
        outcome = mailer._send(mailer._build("s", "t", "<p>t</p>"))
    assert outcome == mailer.Outcome(False, "failed: SMTPRecipientsRefused"), "公开页面只写错误类别"
    assert "a***e@example.org" in caplog.text, "完整的回应留在日志里，地址打码"
    assert "alice@" not in caplog.text and "bob@" not in caplog.text


def test_short_names_and_other_text_are_masked_too() -> None:
    assert mailer.mask_addresses("ab@example.org, a@example.org and alice@example.org") == "a***@example.org, a***@example.org and a***e@example.org"
    assert mailer.mask_email("nobody") == "***"


@pytest.mark.parametrize("coded", ["latin-1", "utf-8"])
def test_an_admin_token_may_have_accents(monkeypatch, coded) -> None:
    """浏览器按 Latin-1 发请求头，curl 按 UTF-8。测试客户端会把两种都改成 UTF-8，所以直接给原始字节。"""
    def request(token: str) -> Request:
        return Request({"type": "http", "headers": [(b"x-admin-token", token.encode(coded))]})

    monkeypatch.setattr(config, "ADMIN_TOKEN", "clé")
    main.require_admin(request("clé"))
    with pytest.raises(HTTPException):
        main.require_admin(request("cle"))


def test_a_refused_recipient_is_not_counted_as_reached(monkeypatch, caplog) -> None:
    """服务器只拒收其中几位时，smtplib 不抛异常，只在返回值里说。"""
    class Server:
        def send_message(self, msg): return {"bob@example.org": (550, b"no such user bob@example.org")}
        def quit(self): ...

    monkeypatch.setattr(config, "MAIL_TO", ["alice@example.org", "bob@example.org"])
    monkeypatch.setattr(mailer, "_connect_with_fallback", lambda: (Server(), False))
    outcome = mailer._send(mailer._build("s", "t", "<p>t</p>"))
    assert outcome == mailer.Outcome(True, "sent to 1 recipient (1 refused)", ("bob@example.org",)), "别人已经收到了，不能整封重发"
    assert mailer.public_status(outcome.status) == outcome.status
    assert "b***b@example.org" in caplog.text and "550" in caplog.text and "bob@" not in caplog.text


@pytest.mark.parametrize("raw, sender", [
    ("m@example.org", ("BIS Working Papers Monitor", "m@example.org")), ("BIS Digest <m@example.org>", ("BIS Digest", "m@example.org")),
    ("<m@example.org>", ("BIS Working Papers Monitor", "m@example.org")), ('"BIS, weekly" <m@example.org>', ("BIS, weekly", "m@example.org")),
    ("BIS, weekly <m@example.org>", ("BIS, weekly", "m@example.org")), ("BIS 工作论文监控", ("BIS 工作论文监控", "login@example.org")),
    ("BIS Digest", ("BIS Digest", "login@example.org")),
])
def test_the_sender_may_be_an_address_a_name_or_both(monkeypatch, raw, sender) -> None:
    from email.utils import parseaddr

    monkeypatch.setattr(config, "SITE_TITLE", "BIS Working Papers Monitor")
    monkeypatch.setattr(config, "MAIL_FROM", raw)
    monkeypatch.setattr(config, "SMTP_USER", "login@example.org")
    msg = mailer.build_digest([])
    assert parseaddr(str(msg["From"])) == sender and msg["From"].addresses[0].addr_spec == sender[1]


@pytest.mark.parametrize("error", [
    UnicodeEncodeError("ascii", "ab\u00a0cd", 2, 3, "ordinal not in range(128)"),
    TimeoutError("timed out"), ValueError("bad header"),
    mailer.smtplib.SMTPAuthenticationError(535, b"5.7.8 smtp.example.org"),
])
@pytest.mark.parametrize("step", ["_connect_with_fallback", "build_digest"])
def test_any_error_while_sending_counts_as_not_sent(tmp_path, monkeypatch, error, step) -> None:
    """漏掉一种异常，投递就停在 sending；下次启动按「可能已送达」处理，论文再也不会发。"""
    from app import pipeline
    from test_pipeline import FakeClient, make_stub, use_client

    monkeypatch.setattr(config, "BASELINE_MARKER", tmp_path / ".baselined")
    monkeypatch.setattr(config, "EXPORT_DIR", tmp_path / "archive")
    monkeypatch.setattr(config, "MIN_BASELINE_PAPERS", 1)
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    monkeypatch.setattr(config, "MAIL_TO", ["alice@example.org"])

    def fail(*args):
        raise error

    monkeypatch.setattr(mailer, step, fail)
    with db.session(tmp_path / "t.db") as store:
        use_client(monkeypatch, FakeClient([make_stub("1369")]))
        pipeline.run_check(store, trigger="baseline")
        use_client(monkeypatch, FakeClient([make_stub("1370", "2026-07-20"), make_stub("1369")]))
        result = pipeline.run_check(store, trigger="test")
        assert result.status == "ok" and result.email_status.startswith(f"failed: {type(error).__name__}")
        assert "example" not in result.email_status and "\u00a0" not in result.email_status
        assert db.last_delivery(store)["status"] == "failed"
        db.reconcile_interrupted(store)
        assert [r["series"] for r in db.unreported(store)] == ["1370"], "改好密码重启之后还要能发出去"


@pytest.mark.parametrize("error, says", [
    (None, "Login works: smtp.example.org:587. No email was sent."),
    (mailer.smtplib.SMTPAuthenticationError(535, b"5.7.8 no"), "Login failed: 535. Error 535 usually means"),
    (mailer.smtplib.SMTPAuthenticationError(454, b"4.7.0 later"), "Login failed: 454"),
    (TimeoutError("timed out"), "Connection failed: TimeoutError: timed out"),
    (UnicodeEncodeError("ascii", "ab\uff10cd", 2, 3, "ordinal not in range(128)"), "Connection failed: UnicodeEncodeError"),
])
def test_checking_the_login_explains_what_is_wrong(client, monkeypatch, error, says) -> None:  # noqa: F811
    """只登录、不发信。哪种错误都要说得出原因，不能变成一个 500。"""
    for name, value in (("SMTP_HOST", "smtp.example.org"), ("SMTP_PORT", 587), ("SMTP_USER", "me@example.org"),
                        ("SMTP_PASSWORD", "x"), ("MAIL_TO", ["alice@example.org"])):
        monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(mailer, "probe_egress", lambda: {})

    def connect(force_ipv4: bool = False):
        if error:
            raise error
        return type("Server", (), {"quit": lambda self: None})()

    monkeypatch.setattr(mailer, "_connect", connect)
    answer = client.post("/admin/check-smtp", headers=ADMIN)
    assert answer.status_code == 200 and answer.json()["ok"] is (error is None)
    assert answer.json()["result"].startswith(says)
    monkeypatch.setattr(config, "MAIL_TO", ["alice@example.org bob@example.org"])
    assert "MAIL_TO" in client.post("/admin/check-smtp", headers=ADMIN).json()["result"], "用空格隔开的几个地址"
    monkeypatch.setattr(config, "SMTP_USER", "apikey")
    monkeypatch.setattr(config, "MAIL_FROM", "BIS Digest")
    assert "MAIL_FROM needs an address" in client.post("/admin/check-smtp", headers=ADMIN).json()["result"]
    monkeypatch.setattr(config, "MAIL_FROM", "监控@example.org")
    for path in ("/admin/check-smtp", "/admin/test-email"):
        answer = client.post(path, headers=ADMIN)
        assert answer.status_code == 200 and not answer.json()["ok"] and "UnicodeEncodeError" in answer.json()["result"]


def test_a_mail_that_was_not_sent_is_never_reported_as_sent(monkeypatch) -> None:
    monkeypatch.setattr(config, "EMAIL_ENABLED", False)
    for send in (mailer.send_empty_notice, lambda: mailer.send_digest([])):
        assert send() == mailer.Outcome(False, "skipped (SMTP not configured)")
    assert mailer.send_test() == mailer.Outcome(False, "Not set: SMTP_USER, SMTP_PASSWORD, MAIL_TO")
    monkeypatch.setattr(mailer, "_ipv4_for", lambda host: None)
    with pytest.raises(OSError, match="has no A record"):       # 不拦下来，smtplib 会去连本机
        mailer._connect(force_ipv4=True)


def test_mail_falls_back_to_ipv4_only_without_a_route(monkeypatch) -> None:
    """容器没有 IPv6 出口时换 IPv4 再连一次；密码错之类的不重试，免得账号被锁。"""
    tried: list[bool] = []

    def connect(force_ipv4: bool = False):
        tried.append(force_ipv4)
        if not force_ipv4:
            raise OSError(code, "no route")
        return "server"

    monkeypatch.setattr(mailer, "_connect", connect)
    code = mailer.errno.ENETUNREACH
    assert mailer._connect_with_fallback() == ("server", True) and tried == [False, True]
    code = mailer.errno.ECONNREFUSED
    with pytest.raises(OSError):
        mailer._connect_with_fallback()
    assert tried == [False, True, False]


@pytest.mark.parametrize("stored, shown", [
    ("sent -> alice@example.org, 'bob'@example.org, \"a b\"@example.org", "sent to 3 recipients"),
    ("sent -> alice@[192.0.2.5]", "sent to 1 recipient"),
    ("failed: SMTPAuthenticationError: (535, b'5.7.8 smtp.example.org says no to alice@example.org')",
     "failed: SMTPAuthenticationError"),
    ("failed: SMTPDataError 550", "failed: SMTPDataError 550"),
    ("failed: not confirmed by the external mailer", "failed: not confirmed by the external mailer"),
    ("skipped (no new papers)", "skipped (no new papers)"),
    (r"note: Rejected recipients:\nalice@example.org\nbob@example.org", "note: Rejected recipients:"),
])
def test_runs_page_shows_no_addresses_or_server_replies(client, stored, shown) -> None:  # noqa: F811
    with db.session() as store:
        run = db.start_run(store, "schedule")
        db.finish_run(store, run, status="ok", email_status=stored)
    body = html.unescape(client.get("/runs").text)
    assert shown in body
    for secret in ("alice@", "bob@", "bob'", 'a b"', "192.0.2.5", "smtp.example.org", "5.7.8"):
        assert secret not in body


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


@pytest.mark.parametrize("status, channel, hours, problem", [
    ("failed", "smtp", 0, "undelivered"), ("sent", "smtp", 0, ""), ("assumed_sent", "smtp", 0, "unconfirmed"),
    ("partly_sent", "smtp", 0, "refused"), ("sending", "external", 0, ""), ("sending", "external", 2, "undelivered"),
])
def test_undelivered_digest_is_visible(client, monkeypatch, status, channel, hours, problem) -> None:  # noqa: F811
    """发信连续失败时检查本身是成功的，论文只是一周一周地留着没发。有人被拒收、没等到确认，也要说出来。"""
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    _run_finished(0)
    created = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    with db.session() as store:
        db.settle_delivery(store, db.open_delivery(store, 1, []), "failed")       # 更早的一次，不算数
        delivery = db.open_delivery(store, 1, ["/publ/work1366"], channel=channel)
        db.settle_delivery(store, delivery, status)
        store.execute("UPDATE deliveries SET created_at = ? WHERE id = ?", (created, delivery))
    strict = client.get("/healthz?strict=1")
    assert (strict.status_code, strict.json()["status"]) == ((503, problem) if problem else (200, "ok"))
    assert client.get("/healthz").status_code == 200
    says = {"undelivered": "The latest digest was not delivered.", "refused": "The mail server refused a recipient",
            "unconfirmed": "The latest digest may not have arrived"}
    home = client.get("/").text
    assert [name for name, text in says.items() if text in home] == ([problem] if problem else [])


@pytest.mark.parametrize("doubt", ["partly_sent", "assumed_sent"])
def test_a_doubt_ends_with_the_next_mail_that_reaches_everybody(client, monkeypatch, doubt) -> None:  # noqa: F811
    """地址改好之后发一封测试邮件，人人都收得到，就不用让监控一直红到下周。"""
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    monkeypatch.setattr(config, "MAIL_TO", ["Ann <ann@example.org>", "bob@example.org"])
    _run_finished(0)

    def strict() -> str:
        return client.get("/healthz?strict=1").json()["status"]

    def digest(state: str, at: str) -> None:
        with monkeypatch.context() as patch, db.session() as store:
            patch.setattr(db, "utcnow", lambda: at)
            db.settle_delivery(store, db.open_delivery(store, 1, ["/publ/work1366"]), state)

    def test_mail(outcome: mailer.Outcome) -> dict:
        monkeypatch.setattr(mailer, "send_test", lambda: outcome)
        return client.post("/admin/test-email", headers=ADMIN).json()

    digest(doubt, "2026-12-21T01:00:00+00:00")
    assert strict() == {"partly_sent": "refused", "assumed_sent": "unconfirmed"}[doubt]
    answer = test_mail(mailer.Outcome(True, "sent to 1 recipient (1 refused)", ("ann@example.org",)))
    assert (answer["sent_to"], answer["refused"]) == (["bob@example.org"], ["Ann <ann@example.org>"]) and strict() != "ok"
    answer = test_mail(mailer.Outcome(False, "failed: X"))
    assert (answer["ok"], answer["sent_to"]) == (False, []) and strict() != "ok"
    answer = test_mail(mailer.Outcome(True, "sent to 2 recipients"))
    assert answer["sent_to"] == config.MAIL_TO and strict() == "ok"
    digest(doubt, "2099-01-01T01:00:00+00:00")
    assert strict() != "ok", "测试邮件只管它之前的那一期"
    digest("sent", "2099-01-08T01:00:00+00:00")
    assert strict() == "ok"
    digest(doubt, "2099-01-15T01:00:00+00:00")
    monkeypatch.setattr(config, "EMAIL_ENABLED", False)
    assert strict() == "ok", "不再发信了，就不必再提"


def test_the_warning_ends_when_nothing_waits_any_more(client) -> None:  # noqa: F811
    """发信失败之后停用邮箱、改由归档算送达：论文都已报告，不能一直警告「没有送到」。"""
    _run_finished(0)
    with db.session() as store:
        db.settle_delivery(store, db.open_delivery(store, 1, ["/publ/work1366", "/publ/work1369"]), "failed")
    assert client.get("/healthz?strict=1").status_code == 503
    with db.session() as store:
        db.mark_reported(store, ["/publ/work1366"])
    assert client.get("/healthz?strict=1").status_code == (503 if _waiting() else 200)
    with db.session() as store:
        db.mark_reported(store, _waiting())
    assert client.get("/healthz?strict=1").status_code == 200
    assert "latest digest was not delivered" not in client.get("/").text


def _waiting() -> list[str]:
    with db.session() as store:
        return [row["path"] for row in db.unreported(store)]


def test_a_forgotten_recipient_does_not_lose_the_digest(client, monkeypatch, lang) -> None:  # noqa: F811
    """填了密码却漏了 MAIL_TO：以前当成「没配邮箱」，论文直接标成已报告，简报没人收到，以后也不会再发。"""
    from app import pipeline
    from test_pipeline import FakeClient, make_stub, use_client

    use_client(monkeypatch, FakeClient([make_stub("1366")]))
    monkeypatch.setattr(config, "MIN_LIST_RATIO", 0)
    monkeypatch.setattr(config, "SMTP_USER", "me@example.org")
    monkeypatch.setattr(config, "SMTP_PASSWORD", "x")
    monkeypatch.setattr(config, "MAIL_MISSING", ["MAIL_TO"])
    with db.session() as store:
        result = pipeline.run_check(store)
    assert (result.delivered, result.email_status) == (False, lang(
        "not sent (MAIL_TO is not set; papers remain unreported)", "未发信（没有设置 MAIL_TO，论文保持未报告）"))
    assert _waiting() == result.new_paths != []
    assert client.get("/healthz?strict=1").json()["status"] == "undelivered"
    assert lang("MAIL_TO is not set; new papers wait until it is set", "没有设置 MAIL_TO；新论文先留着，设好之后一起发") in client.get("/runs").text
    _run_finished(0)
    home = client.get("/").text
    assert lang("because MAIL_TO is not set. They wait until it is.", "没有设置 MAIL_TO，新论文还没有寄出") in home
    assert lang("sent again after the next check", "会在下次检查后重发") not in home, "补上之前，再查几次也不会发"
    with monkeypatch.context() as patch:
        patch.setattr(scheduler, "is_running", lambda: True)
        assert client.get("/healthz?strict=1").status_code == 200, "检查进行中，新论文还没轮到发"
    monkeypatch.setattr(mailer, "probe_egress", lambda: {})
    login = client.post("/admin/check-smtp", headers=ADMIN).json()
    assert (login["ok"], login["result"]) == (False, lang("Not set: MAIL_TO", "未设置：MAIL_TO")), "登录成功但没有收件人，不能说一切正常"

    monkeypatch.setattr(config, "MAIL_MISSING", [])
    monkeypatch.setattr(config, "MAIL_TO", ["me@example.org"])
    monkeypatch.setattr(config, "EMAIL_ENABLED", True)
    monkeypatch.setattr(mailer, "send_digest", lambda papers, register: (True, f"sent {len(papers)}"))
    with db.session() as store:
        assert pipeline.run_check(store).email_status == f"sent {result.new_count}", "补上之后一起发"
    assert _waiting() == [] and client.get("/healthz?strict=1").status_code == 200


def test_latest_digest_ignores_failed_checks(client) -> None:  # noqa: F811
    _run_finished(15, paths=("/publ/work1369",))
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
        store.execute("UPDATE papers SET first_seen_at = '2026-12-20T23:00:00+00:00' WHERE series = '1366'")
    assert "Last check 2026-12-25 09:30 (Asia/Shanghai)" in client.get("/").text
    runs = client.get("/runs").text
    assert "2026-12-25 09:30" in runs
    assert "Started (Asia/Shanghai)</th>" in runs and 'data-label="Started (Asia/Shanghai)"' in runs, "手机上没有表头"
    paper = re.sub(r"\s+", " ", client.get("/paper/1366").text)
    assert "First seen 2026-12-21 07:00" in paper and "times in Asia/Shanghai" in paper


# ---------------------------------------------------------------- 外部代发
ADMIN = {"X-Admin-Token": "test-token"}


@pytest.fixture
def relay(client, monkeypatch):  # noqa: F811
    """一篇新论文，等着由 GitHub Actions 代发。"""
    from test_pipeline import FakeClient, make_stub, use_client

    monkeypatch.setattr(config, "EXTERNAL_MAILER", True)
    monkeypatch.setattr(config, "MIN_LIST_RATIO", 0)
    monkeypatch.setattr(config, "MAIL_TO", ["alice@example.org"])
    monkeypatch.setattr(config, "EMAIL_ENABLED", False)
    use_client(monkeypatch, FakeClient([make_stub("1400", "2026-12-20")]))
    with db.session() as store:
        db.mark_reported(store, [r["path"] for r in db.unreported(store)])
    return client


def test_the_relay_is_told_that_the_recipients_are_missing(relay, monkeypatch, lang) -> None:
    """以前返回空的收件人列表，工作流只会说「返回的内容不对，接口可能变了」。"""
    monkeypatch.setattr(config, "MAIL_TO", [])
    runs = relay.get("/runs").text
    assert lang("MAIL_TO is not set", "没有设置 MAIL_TO") in runs
    for path in ("/admin/prepare-digest", "/admin/preview-digest"):
        answer = relay.post(path, headers=ADMIN)
        assert answer.status_code == 503 and "MAIL_TO" in answer.json()["detail"]
    with db.session() as store:
        assert db.last_run(store) is None and db.last_delivery(store) is None, "没有白跑一次检查"
    monkeypatch.setattr(config, "EXTERNAL_MAILER", False)
    assert relay.post("/admin/preview-digest", headers=ADMIN).status_code == 200, "没配邮件的站也能看样张"


def test_the_relay_is_told_why_there_is_nothing_to_send(relay) -> None:
    """工作流按这几个状态码说明原因。409 时不能开投递：那次检查自己会把论文带走。"""
    assert relay.post("/admin/confirm-delivery?delivery_id=77", headers=ADMIN).status_code == 404
    with scheduler._run_lock:
        answer = relay.post("/admin/prepare-digest", headers=ADMIN)
    assert (answer.status_code, answer.json()["detail"]) == (409, "A check is already running; try again later.")
    with db.session() as store:
        assert db.last_delivery(store) is None
        store.execute("DELETE FROM papers")
    assert relay.post("/admin/preview-digest", headers=ADMIN).status_code == 404


def test_a_check_started_by_hand_answers_with_its_result(relay, monkeypatch) -> None:
    """管理台按这些字段显示结果。send_email=false 是演练：什么都不标记。"""
    monkeypatch.setattr(config, "EXTERNAL_MAILER", False)
    dry = relay.post("/admin/run?send_email=false", headers=ADMIN).json()
    assert (dry["status"], dry["new_count"], dry["new_paths"], dry["delivered"]) == ("ok", 1, ["/publ/work1400"], False)
    assert dry["listed_count"] == 1 and dry["export_path"].endswith(".md") and dry["error"] == "" and _waiting() == ["/publ/work1400"]
    real = relay.post("/admin/run", headers=ADMIN).json()
    assert (real["delivered"], real["message"]) == (True, "Found 1 new paper.") and _waiting() == []

    names = zipfile.ZipFile(io.BytesIO(relay.get("/admin/export.zip", headers=ADMIN).content)).namelist()
    assert {name.split("/")[0] for name in names} == {"README.md", "digests", "papers"} and "papers/work1400.md" in names


def test_the_relay_is_told_that_the_check_failed(relay, monkeypatch) -> None:
    from test_pipeline import FakeClient, use_client

    use_client(monkeypatch, FakeClient([]))         # 一条都没有的列表
    monkeypatch.setattr(config, "MIN_LIST_RATIO", 0.9)
    _run_finished(1, paths=())
    answer = relay.post("/admin/prepare-digest", headers=ADMIN)
    assert answer.status_code == 500 and "partial listing" in answer.json()["detail"]
    with db.session() as store:
        assert db.last_delivery(store) is None


def test_without_a_token_nobody_gets_in(relay, monkeypatch) -> None:
    """没设 ADMIN_TOKEN 时，管理接口全部关闭，而不是对谁都放行。"""
    monkeypatch.setattr(config, "ADMIN_TOKEN", "")
    from app.main import app

    routes = [(route.path, method) for route in app.routes for method in getattr(route, "methods", None) or ()
              if route.path.startswith("/admin/") and method in ("GET", "POST")]
    assert len(routes) >= 9
    for path, method in routes:
        for headers in ({}, {"X-Admin-Token": ""}, ADMIN):
            assert relay.request(method, path, headers=headers).status_code == 503, (path, headers)


def _status(client) -> str:  # noqa: F811
    with db.session() as store:
        return db.last_run(store)["email_status"]


def test_a_confirmed_relay_shows_as_sent_on_the_run_page(relay) -> None:
    prepared = relay.post("/admin/prepare-digest", headers=ADMIN).json()
    assert prepared["count"] == 1 and prepared["recipients"] == ["alice@example.org"]
    assert _status(relay) == "waiting for the external mailer to confirm"
    done = relay.post(f"/admin/confirm-delivery?delivery_id={prepared['delivery_id']}", headers=ADMIN).json()
    assert done["marked"] == 1
    assert _status(relay) == "sent by the external mailer"
    again = relay.post(f"/admin/confirm-delivery?delivery_id={prepared['delivery_id']}", headers=ADMIN).json()
    assert again == {"ok": True, "already": "sent", "marked": 0}
    assert relay.post("/admin/prepare-digest", headers=ADMIN).json()["count"] == 0
    for wrong in ("0", str(2 ** 63), "x"):
        assert relay.post(f"/admin/confirm-delivery?delivery_id={wrong}", headers=ADMIN).status_code == 422, wrong


def test_a_second_prepare_returns_the_digest_still_waiting_to_be_confirmed(relay) -> None:
    """代发还没确认时再 prepare，必须交回同一条投递，不能另开一条再寄一遍。"""
    first = relay.post("/admin/prepare-digest", headers=ADMIN).json()
    second = relay.post("/admin/prepare-digest", headers=ADMIN).json()
    assert first["count"] == 1 and second["delivery_id"] == first["delivery_id"] and second["paths"] == first["paths"]
    assert relay.get("/healthz").json()["email_enabled"] is True
    with db.session() as store:
        rows = store.execute("SELECT id, status FROM deliveries ORDER BY id").fetchall()
        assert [(row["id"], row["status"]) for row in rows] == [(first["delivery_id"], "sending")]
        assert db.get_paper(store, "/publ/work1400")["reported_at"] is None
    ran = relay.post("/admin/run?send_email=false", headers=ADMIN)
    assert ran.status_code == 200
    with db.session() as store:
        assert db.get_delivery(store, first["delivery_id"])["status"] == "sending"
    assert relay.get("/healthz?strict=1").status_code == 200
    done = relay.post(f"/admin/confirm-delivery?delivery_id={first['delivery_id']}", headers=ADMIN).json()
    assert done["marked"] == 1
    assert relay.post("/admin/prepare-digest", headers=ADMIN).json()["count"] == 0


def test_a_restart_before_the_confirmation_does_not_send_twice(relay) -> None:
    """服务在代发期间重启：对账先判为失败；邮件其实已发出，迟到的确认照样要标记。"""
    prepared = relay.post("/admin/prepare-digest", headers=ADMIN).json()
    with db.session() as store:
        assert db.reconcile_interrupted(store)["external_failed"] == 1
    assert _status(relay) == "failed: not confirmed by the external mailer"
    done = relay.post(f"/admin/confirm-delivery?delivery_id={prepared['delivery_id']}", headers=ADMIN).json()
    assert done["marked"] == 1
    assert relay.post("/admin/prepare-digest", headers=ADMIN).json()["count"] == 0


def test_a_late_confirmation_closes_the_digest_opened_after_the_restart(relay) -> None:
    """重启后已经另开了一期，旧确认才到：论文标上之后，不能再把同一期交出去。"""
    first = relay.post("/admin/prepare-digest", headers=ADMIN).json()
    with db.session() as store:
        db.reconcile_interrupted(store)
    second = relay.post("/admin/prepare-digest", headers=ADMIN).json()
    assert second["delivery_id"] != first["delivery_id"] and second["count"] == 1
    relay.post(f"/admin/confirm-delivery?delivery_id={first['delivery_id']}", headers=ADMIN)
    with db.session() as store:
        assert db.get_delivery(store, second["delivery_id"])["status"] == "sent"
        assert db.get_paper(store, "/publ/work1400")["reported_at"]
    again = relay.post("/admin/prepare-digest", headers=ADMIN).json()
    assert again["count"] == 0


def test_a_late_confirmation_does_not_reissue_a_paper_the_newer_digest_still_holds(relay, monkeypatch) -> None:
    """旧确认迟到时，新一期里已经报告过的那篇不能再交出去；还没报告的那篇要留下。"""
    from test_pipeline import FakeClient, make_stub, use_client

    first = relay.post("/admin/prepare-digest", headers=ADMIN).json()
    with db.session() as store:
        db.reconcile_interrupted(store)
    use_client(monkeypatch, FakeClient([make_stub("1400", "2026-12-20"), make_stub("1401", "2026-12-21")]))
    second = relay.post("/admin/prepare-digest", headers=ADMIN).json()
    assert set(second["paths"]) == {"/publ/work1400", "/publ/work1401"}
    relay.post(f"/admin/confirm-delivery?delivery_id={first['delivery_id']}", headers=ADMIN)
    again = relay.post("/admin/prepare-digest", headers=ADMIN).json()
    assert again["delivery_id"] == second["delivery_id"]
    assert again["paths"] == ["/publ/work1401"] and again["count"] == 1
    with db.session() as store:
        assert db.get_paper(store, "/publ/work1400")["reported_at"]
        assert db.get_paper(store, "/publ/work1401")["reported_at"] is None
        assert json.loads(db.get_delivery(store, second["delivery_id"])["paths"]) == ["/publ/work1401"]


def test_a_check_does_not_replace_a_paper_the_mailer_still_has(relay, monkeypatch) -> None:
    """代发还没确认时，检查不能把这一期里的论文换成另一篇，也不能把投递结掉。"""
    from app.bis import PaperStub
    from test_pipeline import FakeClient, use_client

    first = relay.post("/admin/prepare-digest", headers=ADMIN).json()
    kept = PaperStub("/publ/work1366", "1366", "Assessing the effects of recent provisioning rules",
                     ["F. Gamboa", "C. Sanchez-Quinto"], "2026-07-09")
    replacement = PaperStub("/publ/work1400", "1400", "Inflation in small economies", ["Bo Kim"], "2026-12-20")
    use_client(monkeypatch, FakeClient([kept, replacement]))
    assert relay.post("/admin/run?send_email=false", headers=ADMIN).status_code == 200
    with db.session() as store:
        paper = db.get_paper(store, "/publ/work1400")
        assert paper["title"] == "Paper 1400 on exchange rate dynamics"
        assert db.get_delivery(store, first["delivery_id"])["status"] == "sending"
        assert json.loads(db.get_delivery(store, first["delivery_id"])["paths"]) == first["paths"]
        assert db.parked(store) == {}
    again = relay.post("/admin/prepare-digest", headers=ADMIN).json()
    assert again["delivery_id"] == first["delivery_id"] and again["paths"] == first["paths"]
    relay.post(f"/admin/confirm-delivery?delivery_id={first['delivery_id']}", headers=ADMIN)
    relay.post("/admin/run?send_email=false", headers=ADMIN)
    with db.session() as store:
        assert db.get_paper(store, "/publ/work1400")["title"] == "Inflation in small economies"
        assert db.get_paper(store, "/publ/work1400")["reported_at"] is None


def test_a_waiting_digest_keeps_the_paper_it_handed_out(relay, monkeypatch) -> None:
    """作者当时没读到，等待确认期间刊号上换成同标题的另一篇：再取这一期，内容还是交出去的那份。"""
    from app.bis import PaperDetail, PaperStub
    from test_pipeline import FakeClient, use_client

    first = relay.post("/admin/prepare-digest", headers=ADMIN).json()
    with db.session() as store:
        store.execute("UPDATE papers SET authors = '[]', abstract = 'Original cycles without authors.' WHERE path = '/publ/work1400'")
        store.commit()
    kept = PaperStub("/publ/work1366", "1366", "Assessing the effects of recent provisioning rules",
                     ["F. Gamboa", "C. Sanchez-Quinto"], "2026-07-09")
    replacement = PaperStub("/publ/work1400", "1400", "Paper 1400 on exchange rate dynamics", ["Bo Kim"], "2026-12-20")
    use_client(monkeypatch, FakeClient([kept, replacement], {
        "/publ/work1400": PaperDetail(abstract="Kim replacement abstract.", authors=["Bo Kim"]),
    }))
    assert relay.post("/admin/run?send_email=false", headers=ADMIN).status_code == 200
    again = relay.post("/admin/prepare-digest", headers=ADMIN).json()
    assert again["delivery_id"] == first["delivery_id"]
    assert "Original cycles without authors." in again["text"]
    assert "Kim replacement abstract." not in again["text"]
    with db.session() as store:
        paper = db.get_paper(store, "/publ/work1400")
        assert json.loads(paper["authors"]) == [] and paper["abstract"] == "Original cycles without authors."


def test_overlapping_prepares_hand_out_one_delivery(relay, monkeypatch) -> None:
    """两次 prepare 叠在开投递的那一步：只能有一条在等确认，两边拿到同一个编号。"""
    import threading

    started, release = threading.Event(), threading.Event()
    real = db.open_delivery

    def held(*args, **kwargs):
        started.set()
        release.wait(2)
        return real(*args, **kwargs)

    monkeypatch.setattr(db, "open_delivery", held)
    answers: list = []

    def call() -> None:
        answers.append(relay.post("/admin/prepare-digest", headers=ADMIN))

    first, second = threading.Thread(target=call), threading.Thread(target=call)
    first.start()
    assert started.wait(2)
    second.start()
    second.join(0.4)
    release.set()
    first.join(2)
    second.join(2)
    bodies = [answer.json() for answer in answers if answer.status_code == 200]
    assert bodies and len({body["delivery_id"] for body in bodies}) == 1
    with db.session() as store:
        rows = store.execute("SELECT id, status FROM deliveries WHERE channel = 'external'").fetchall()
        assert [(row["id"], row["status"]) for row in rows] == [(bodies[0]["delivery_id"], "sending")]


def test_a_failed_smtp_delivery_cannot_be_confirmed(client) -> None:  # noqa: F811
    with db.session() as store:
        delivery = db.open_delivery(store, 1, ["/publ/work1366"])
        db.settle_delivery(store, delivery, "failed")
    answer = client.post(f"/admin/confirm-delivery?delivery_id={delivery}", headers=ADMIN).json()
    assert answer == {"ok": True, "already": "failed", "marked": 0}


def test_preview_is_not_headed_as_new_papers(client) -> None:  # noqa: F811
    preview = client.post("/admin/preview-digest?limit=2", headers=ADMIN).json()
    assert "new paper" not in preview["html"].split("</h1>")[0]
    assert "[Preview]" in preview["html"] and preview["markdown"].startswith("# [Preview]")


def test_a_token_with_other_characters_is_refused(client) -> None:  # noqa: F811
    answer = client.post("/admin/check-smtp", headers={"X-Admin-Token": "密码".encode()})
    assert answer.status_code == 401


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


@pytest.mark.parametrize("full_at", [1, 2, 3])
def test_a_full_disk_leaves_the_archive_as_it_was(tmp_path, monkeypatch, full_at) -> None:
    """写简报、单篇、索引三步，哪一步写满都不留下半份文件，也不丢掉原来的。"""
    monkeypatch.setattr(config, "EXPORT_DIR", tmp_path)
    old = {"series": "1400", "title": "Old title", "pub_date": "", "abstract_url": "https://www.bis.org/a"}
    minute = [datetime(2026, 12, 25, 9, n, tzinfo=timezone.utc) for n in range(3)]
    monkeypatch.setattr(render, "now_local", lambda: minute[0])
    waiting = exporter.write_digest([old]).name
    before = {path.name: path.read_text(encoding="utf-8") for path in tmp_path.rglob("*.*")}
    monkeypatch.setattr(render, "now_local", lambda: minute[1])
    write, written = Path.write_text, []

    def full_disk(path, text, **kwargs):
        written.append(path)
        write(path, text[:len(text) // 2] if len(written) == full_at else text, **kwargs)
        if len(written) == full_at:
            raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", full_disk)
        with pytest.raises(OSError):
            exporter.write_digest([{**old, "title": "New title"}], replaces=waiting)
    after = {path.name: path.read_text(encoding="utf-8") for path in tmp_path.rglob("*.*")}
    if full_at == 3:                            # 单篇已经换好了，是完整的
        assert "New title" in after.pop("work1400.md") and "Old title" in before.pop("work1400.md")
    assert after == before

    monkeypatch.setattr(render, "now_local", lambda: minute[2])
    exporter.write_digest([{**old, "title": "New title"}], replaces=waiting)
    names = sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*.*"))
    assert names == ["README.md", "digests/2026-12-25-0902.md", "papers/work1400.md"]
    assert "2026-12-25-0902" in (index := (tmp_path / "README.md").read_text(encoding="utf-8")) and waiting not in index
