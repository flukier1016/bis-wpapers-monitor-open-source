"""配置解析测试。"""
from __future__ import annotations

import importlib
import re
from pathlib import Path

import pytest

from app import site_defaults


@pytest.fixture(autouse=True)
def restore_config():
    """这里会按改过的环境变量重载 config；用完还原，免得后面的测试跟着变。"""
    from app import config

    before = dict(vars(config))
    yield
    vars(config).update(before)


def _reload(monkeypatch: pytest.MonkeyPatch, **env: str):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    from app import config

    return importlib.reload(config)


class TestSmtpPassword:
    """Gmail 应用专用密码的分组显示格式必须被容错处理。

    Google 网页上按 `abcd efgh ijkl mnop` 分四组显示 16 位密码，照着复制
    就会带上 3 个空格，而 Gmail 的 SMTP 不接受这种形式，只会返回 535 认证
    失败。变量"看上去"完全正常，排查起来很费时间。
    """

    def test_gmail_grouped_format_is_normalised(self, monkeypatch) -> None:
        cfg = _reload(monkeypatch, SMTP_PASSWORD="abcd efgh ijkl mnop")
        assert cfg.SMTP_PASSWORD == "abcdefghijklmnop"

    @pytest.mark.parametrize("blank", ["\u00a0", "\u202f", "\u3000", "\u200b"])
    def test_invisible_separators_from_a_web_page_are_removed(self, monkeypatch, blank) -> None:
        """看着是空格，其实是不换行空格：smtplib 登录时会抛 UnicodeEncodeError。"""
        cfg = _reload(monkeypatch, SMTP_PASSWORD=blank.join(["abcd", "efgh", "ijkl", "mnop"]))
        assert cfg.SMTP_PASSWORD == "abcdefghijklmnop"

    def test_already_stripped_is_untouched(self, monkeypatch) -> None:
        cfg = _reload(monkeypatch, SMTP_PASSWORD="abcdefghijklmnop")
        assert cfg.SMTP_PASSWORD == "abcdefghijklmnop"

    def test_password_with_legitimate_spaces_is_preserved(self, monkeypatch) -> None:
        """别的邮件服务允许密码里有空格，不能一律剥离。"""
        cfg = _reload(monkeypatch, SMTP_PASSWORD="correct horse battery staple!")
        assert cfg.SMTP_PASSWORD == "correct horse battery staple!"

    def test_near_miss_shapes_are_preserved(self, monkeypatch) -> None:
        for value in (
            "abc efgh ijkl mnop",        # 首组只有 3 位
            "abcd efgh ijkl",            # 只有 3 组
            "abcd efgh ijkl mnop qrst",  # 5 组
            "abcd  efgh ijkl mnop",      # 双空格
            "ab-d efgh ijkl mnop",       # 含非字母数字
        ):
            cfg = _reload(monkeypatch, SMTP_PASSWORD=value)
            assert cfg.SMTP_PASSWORD == value, f"{value!r} 被误改"

    def test_surrounding_whitespace_is_trimmed(self, monkeypatch) -> None:
        cfg = _reload(monkeypatch, SMTP_PASSWORD="  secret  ")
        assert cfg.SMTP_PASSWORD == "secret"

    def test_email_enabled_requires_all_three(self, monkeypatch) -> None:
        cfg = _reload(
            monkeypatch, SMTP_USER="a@b.com",
            SMTP_PASSWORD="abcd efgh ijkl mnop", MAIL_TO="x@y.com",
        )
        assert cfg.EMAIL_ENABLED is True

        cfg = _reload(monkeypatch, SMTP_PASSWORD="")
        assert cfg.EMAIL_ENABLED is False


class TestTimezone:
    def test_bad_timezone_falls_back(self, monkeypatch) -> None:
        """时区拼错不该让整个服务起不来。"""
        cfg = _reload(monkeypatch, TIMEZONE="Not/AZone")
        assert cfg.TIMEZONE == "Asia/Shanghai"

    def test_valid_timezone_kept(self, monkeypatch) -> None:
        cfg = _reload(monkeypatch, TIMEZONE="America/New_York")
        assert cfg.TIMEZONE == "America/New_York"


class TestMailTo:
    def test_splits_on_comma_and_semicolon(self, monkeypatch) -> None:
        cfg = _reload(monkeypatch, MAIL_TO=" a@x.com , b@y.com ; c@z.com ")
        assert cfg.MAIL_TO == ["a@x.com", "b@y.com", "c@z.com"]

    def test_empty_is_empty_list(self, monkeypatch) -> None:
        cfg = _reload(monkeypatch, MAIL_TO="")
        assert cfg.MAIL_TO == []

    @pytest.mark.parametrize("raw, expected", [
        ("a@x.com b@y.com", ["a@x.com", "b@y.com"]), ("a@x.com\nb@y.com,", ["a@x.com", "b@y.com"]),
        ("a@x.com，b@y.com；c@z.com、d@w.com", ["a@x.com", "b@y.com", "c@z.com", "d@w.com"]),
        ('"Doe, Jane" <jane@x.com>, 李四 <li@y.com> z@z.com', ['"Doe, Jane" <jane@x.com>', "李四 <li@y.com>", "z@z.com"]),
    ])
    def test_other_ways_to_write_a_list(self, monkeypatch, raw, expected) -> None:
        """用空格隔开时，整串曾被当成一个地址：只有第一个人收得到，页面上还写着已发出。"""
        assert _reload(monkeypatch, MAIL_TO=raw).MAIL_TO == expected


class TestNormalisationFlag:
    """归一化标志供启动日志使用。

    config 是在 import 阶段求值的，那时 logging.basicConfig() 还没跑，
    直接在 config 里打 INFO 日志会被根 logger 丢掉 —— 诊断信息不可见
    等于没有。所以改成置标志、由启动流程输出。
    """

    def test_flag_set_when_spaces_stripped(self, monkeypatch) -> None:
        cfg = _reload(monkeypatch, SMTP_PASSWORD="abcd efgh ijkl mnop")
        assert cfg.SMTP_PASSWORD_NORMALISED is True

    def test_flag_clear_when_already_clean(self, monkeypatch) -> None:
        cfg = _reload(monkeypatch, SMTP_PASSWORD="abcdefghijklmnop")
        assert cfg.SMTP_PASSWORD_NORMALISED is False

    def test_flag_clear_when_unset(self, monkeypatch) -> None:
        cfg = _reload(monkeypatch, SMTP_PASSWORD="")
        assert cfg.SMTP_PASSWORD_NORMALISED is False


class TestExternalMailer:
    """外部代发模式必须关掉进程内定时器。

    不关的话两个调度器会在周一 09:00 抢同一批论文：进程内那次因为
    Railway 封了 SMTP 必然失败，紧接着 GitHub Actions 又跑一次检查。
    """

    def test_defaults_off(self, monkeypatch) -> None:
        monkeypatch.delenv("EXTERNAL_MAILER", raising=False)
        cfg = _reload(monkeypatch)
        assert cfg.EXTERNAL_MAILER is False

    def test_enabled(self, monkeypatch) -> None:
        cfg = _reload(monkeypatch, EXTERNAL_MAILER="true")
        assert cfg.EXTERNAL_MAILER is True

    def test_scheduler_skips_weekly_job(self, monkeypatch) -> None:
        from app import scheduler

        cfg = _reload(monkeypatch, EXTERNAL_MAILER="true")
        monkeypatch.setattr(scheduler, "config", cfg)
        monkeypatch.setattr(scheduler, "_scheduler", None)
        sched = scheduler.start()
        try:
            assert sched.get_job("weekly-bis-check") is None
            assert "GitHub Actions" in scheduler.next_run_time()
        finally:
            sched.shutdown(wait=False)
            monkeypatch.setattr(scheduler, "_scheduler", None)


def test_blank_variables_mean_the_default(monkeypatch) -> None:
    """照抄 .env.example 时很多变量是空着的，效果要和没写一样。"""
    names = ("MAIL_FROM", "SITE_TITLE", "USER_AGENT", "CRON_DAY_OF_WEEK", "MIN_LIST_RATIO", "DATA_DIR",
             "SMTP_HOST", "TIMEZONE", "WORKFLOW_FILE", "CHECK_BUDGET_SECONDS", "STALE_AFTER_DAYS")
    plain = {name: getattr(_reload(monkeypatch, SMTP_USER="me@example.org"), name) for name in names}
    blank = _reload(monkeypatch, **{name: " " for name in names})
    assert {name: getattr(blank, name) for name in names} == plain
    assert blank.MAIL_FROM == "me@example.org"
    assert blank.STALE_AFTER_DAYS == 8, "每周一次，留一天余量"


def test_a_relay_gets_a_shorter_time_budget(monkeypatch) -> None:
    """代发方只等 14 分钟（840 秒），检查必须在那之前收手。"""
    assert _reload(monkeypatch).CHECK_BUDGET_SECONDS == 3600
    assert _reload(monkeypatch, EXTERNAL_MAILER="true").CHECK_BUDGET_SECONDS + 60 < 840
    assert _reload(monkeypatch, CHECK_BUDGET_SECONDS="0").CHECK_BUDGET_SECONDS == 0, "0 是不限，不是没写"


def test_a_site_address_without_a_scheme_is_completed(monkeypatch) -> None:
    """只写域名时，邮件里的链接会变成 <a href='papers.example.org'>，点不开。"""
    for raw, expected in (("papers.example.org/", "https://papers.example.org"), ("http://10.0.0.5:8099", "http://10.0.0.5:8099"),
                          ("HTTPS://papers.example.org", "HTTPS://papers.example.org"), ("", ""), ("[::1]:8099/papers", "https://[::1]:8099/papers")):
        assert _reload(monkeypatch, PUBLIC_URL=raw).PUBLIC_URL == expected


@pytest.mark.parametrize("raw", ["ftp://papers.example.org", "my papers.org", "papers.example.org?a=1", "papers.example.org:80a"])
def test_a_site_address_that_cannot_work_is_not_put_into_links(monkeypatch, caplog, raw) -> None:
    assert _reload(monkeypatch, PUBLIC_URL=raw).PUBLIC_URL == ""
    assert f"PUBLIC_URL={raw} is not a valid value" in caplog.text


@pytest.mark.parametrize("raw, value", [("1", True), ("true", True), ("YES", True), ("on", True), ("0", False), ("False", False), ("no", False), ("off", False)])
def test_ways_to_write_yes_and_no(monkeypatch, caplog, raw, value) -> None:
    cfg = _reload(monkeypatch, RUN_ON_STARTUP=raw, MAIL_ON_EMPTY=raw)
    assert (cfg.RUN_ON_STARTUP, cfg.MAIL_ON_EMPTY) == (value, value) and caplog.text == ""


@pytest.mark.parametrize("raw, day", [
    ("Monday", "mon"), ("wednesday", "wed"), ("Thursday,saturday", "thu,sat"), ("mon-fri", "mon-fri"), ("tue", "tue"), ("*", "*"),
    ("1", "tue"), ("0-4", "mon-fri"), ("", "mon"), ("mon thu", "mon,thu"), ("Mon; Thu;", "mon,thu"), ("Monday - Friday", "mon-fri"),
])
def test_the_day_of_the_week_may_be_written_in_several_ways(monkeypatch, raw, day) -> None:
    """数字按 APScheduler 的算法，0 是周一；换成名字之后，日志和 /runs 上看得出是哪天。"""
    assert _reload(monkeypatch, CRON_DAY_OF_WEEK=raw).CRON_DAY_OF_WEEK == day


@pytest.mark.parametrize("name, raw, default", [
    ("CRON_DAY_OF_WEEK", "someday", "mon"), ("CRON_DAY_OF_WEEK", "fri-mon", "mon"), ("CRON_HOUR", "25", 9), ("CRON_HOUR", "9am", 9),
    ("CRON_MINUTE", "60", 0), ("TIMEZONE", "Peking", "Asia/Shanghai"), ("MIN_LIST_RATIO", "90", 0.9), ("MIN_LIST_RATIO", "nan", 0.9),
    ("FETCH_DELAY_MS", "-1", 400), ("HTTP_TIMEOUT", "0", 30), ("SMTP_PORT", "ssl", 587), ("SMTP_PORT", "0", 587),
    ("CRON_DAY_OF_WEEK", "tue/thu", "mon"), ("CRON_DAY_OF_WEEK", "tue..fri", "mon"), ("CRON_DAY_OF_WEEK", "tuesday and friday", "mon"),
    ("EXTERNAL_MAILER", "ture", False), ("RUN_ON_STARTUP", '"false"', True), ("SMTP_PORT", "70000", 587), ("USER_AGENT", "BIS监控/1.0", site_defaults.USER_AGENT), ("USER_AGENT", "a\nb", site_defaults.USER_AGENT),
])
def test_a_wrong_value_is_reported_and_replaced(monkeypatch, caplog, name, raw, default) -> None:
    """以前有的让服务起不来，有的悄悄换成默认值。"""
    from apscheduler.triggers.cron import CronTrigger

    cfg = _reload(monkeypatch, **{name: raw})
    assert getattr(cfg, name) == default
    shown = str(default).lower() if isinstance(default, bool) else default
    assert f"{name}={raw} is not a valid value; using {shown}" in caplog.text
    CronTrigger(day_of_week=cfg.CRON_DAY_OF_WEEK, hour=cfg.CRON_HOUR, minute=cfg.CRON_MINUTE, timezone=cfg.TIMEZONE)


@pytest.mark.parametrize("name, raw, value", [
    ("MIN_LIST_RATIO", "0.5", 0.5), ("MIN_LIST_RATIO", "0", 0), ("MIN_LIST_RATIO", "1", 1), ("CRON_HOUR", "0", 0), ("CRON_HOUR", "23", 23),
    ("CRON_MINUTE", "59", 59), ("SMTP_PORT", "65535", 65535), ("HTTP_TIMEOUT", "1", 1), ("RETRY_REPORTED", "0", 0),
])
def test_values_at_the_edge_are_used(monkeypatch, caplog, name, raw, value) -> None:
    assert getattr(_reload(monkeypatch, **{name: raw}), name) == value and caplog.text == ""


@pytest.mark.parametrize("env, missing", [
    ({}, []), ({"MAIL_TO": "a@example.org"}, ["SMTP_USER", "SMTP_PASSWORD"]), ({"SMTP_USER": "a@example.org", "MAIL_TO": "a@example.org"}, ["SMTP_PASSWORD"]),
    ({"SMTP_USER": "a@example.org", "SMTP_PASSWORD": "x"}, ["MAIL_TO"]),
    ({"SMTP_PASSWORD": "x"}, ["SMTP_USER", "MAIL_TO"]),
    ({"EXTERNAL_MAILER": "true"}, ["MAIL_TO"]), ({"EXTERNAL_MAILER": "true", "MAIL_TO": "a@example.org"}, []),
    ({"SMTP_USER": "a@example.org", "SMTP_PASSWORD": "x", "MAIL_TO": "a@example.org"}, []),
])
def test_an_incomplete_mail_account_is_not_the_same_as_none(monkeypatch, env, missing) -> None:
    assert _reload(monkeypatch, **env).MAIL_MISSING == missing


def test_every_variable_is_in_the_example_file() -> None:
    """README 说 .env.example 里列着全部变量。"""
    root = Path(__file__).resolve().parent.parent
    code = "".join((root / "app" / name).read_text(encoding="utf-8") for name in ("config.py", "i18n.py"))
    used = set(re.findall(r'(?:_[a-z]+|getenv)\(\s*"([A-Z][A-Z_]+)"', code))
    example = re.findall(r"^(?:# )?([A-Z][A-Z_]+)=", (root / ".env.example").read_text(encoding="utf-8"), re.M)
    assert {"UI_LANG", "SMTP_PASSWORD", "MAIL_TO", "CRON_HOUR", "TIMEZONE", "PUBLIC_URL"} <= used
    assert set(example) == used and len(example) == len(set(example))


@pytest.mark.parametrize("value, repo, reported", [
    ("owner/repo", "owner/repo", False), ("https://github.com/owner/repo.git", "owner/repo", False), ("github.com/owner/my.repo/", "owner/my.repo", False),
    ("https://example.org/x/owner/repo", site_defaults.GITHUB_REPO, True), ("repo", site_defaults.GITHUB_REPO, True),
])
def test_the_repository_may_be_given_as_an_address(monkeypatch, caplog, value, repo, reported) -> None:
    assert _reload(monkeypatch, GITHUB_REPO=value).GITHUB_REPO == repo
    assert ("GITHUB_REPO" in caplog.text) is reported


@pytest.mark.parametrize("value, reported", [("zh_CN", False), ("EN", False), ("", False), ("de", True), ("chinese", True)])
def test_an_unknown_language_is_reported(monkeypatch, caplog, value, reported) -> None:
    _reload(monkeypatch, UI_LANG=value)
    assert (f"UI_LANG={value}" in caplog.text) is reported


def test_a_path_may_start_in_the_home_folder(monkeypatch) -> None:
    cfg = _reload(monkeypatch, HOME="/home/me", DATA_DIR="~/bis", DB_PATH="~/x.db", EXPORT_DIR="~/notes")
    assert [str(path) for path in (cfg.DATA_DIR, cfg.DB_PATH, cfg.EXPORT_DIR)] == ["/home/me/bis", "/home/me/x.db", "/home/me/notes"]


def test_the_prefix_of_the_subject_can_be_left_out(monkeypatch) -> None:
    assert _reload(monkeypatch, MAIL_SUBJECT_PREFIX=" ").MAIL_SUBJECT_PREFIX == ""
    monkeypatch.delenv("MAIL_SUBJECT_PREFIX")
    assert _reload(monkeypatch).MAIL_SUBJECT_PREFIX == "[BIS Working Papers]"


def test_commands_in_the_readme_can_be_pasted() -> None:
    """zsh（Mac 默认）在命令行里不认 # 注释，后半句会被当成参数。"""
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    blocks = re.findall(r"^ *```(?:sh|bash)\n(.*?)^ *```", readme, re.S | re.M)
    assert blocks and [line for block in blocks for line in block.splitlines() if re.search(r"(^|\s)#", line)] == []
