"""测试环境：不读本机的 .env 和邮件、token 等环境变量，界面固定英文，不许真的联网。

config 在导入时就把环境变量读成常量，所以这些要赶在导入 app 之前做完。
不这样的话，开发机 .env 里真实的 SMTP 密码会进到测试里，漏打一个桩就会真的发信。
"""
from __future__ import annotations

import os
import socket

import dotenv
import pytest

dotenv.load_dotenv = lambda *args, **kwargs: False
for _name in list(os.environ):
    if _name.startswith(("SMTP_", "MAIL_", "SCHEDULE_", "FETCH_", "RAILWAY_", "CRON_", "MIN_")) or _name in {
        "ADMIN_TOKEN", "PUBLIC_URL", "SITE_TITLE", "GITHUB_REPO", "USER_AGENT", "DATA_DIR",
        "EXTERNAL_MAILER", "STRICT_DATA_DIR", "TIMEZONE", "RUN_ON_STARTUP", "STALE_AFTER_DAYS",
        "CHECK_BUDGET_SECONDS", "RETRY_REPORTED", "MAX_DETAIL_FETCH", "BACKFILL_RECENT", "WORKFLOW_FILE",
        "RANKING_FILE",
    }:
        del os.environ[_name]
os.environ["UI_LANG"] = "en"


from app import config, i18n, ranking, site_defaults  # noqa: E402  要等上面的环境清理做完

# 各份副本自己的措辞和开关不进共用测试；要测它们的副本另写测试文件
site_defaults.TRANSLATIONS = {}
site_defaults.NOTES_FIRST = False
site_defaults.SHOW_RUN_ERRORS = False


class Language(str):
    """当前界面语言；调用它就按语言挑出期望的文字：lang("Papers", "论文库")。"""

    def __call__(self, en, zh):
        return {"en": en, "zh": zh}[self]


@pytest.fixture(params=["en", "zh"])
def lang(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Language:
    """用到它的测试中英文各跑一遍。"""
    monkeypatch.setattr(i18n, "LANG", request.param)
    return Language(request.param)


@pytest.fixture(autouse=True)
def built_in_ranking() -> None:
    """排序规则读进来就缓存着；每个测试都从内置规则开始。"""
    ranking._state = ranking._State(ranking.parse(ranking.BUILT_IN.read_text(encoding="utf-8")))


@pytest.fixture(autouse=True)
def own_data_folder(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """数据默认放在 ./data。漏了改道的测试会把编的论文写进本机真正的归档和库里。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "unnamed.db")
    monkeypatch.setattr(config, "EXPORT_DIR", tmp_path / "archive")
    monkeypatch.setattr(config, "BASELINE_MARKER", tmp_path / config.BASELINE_MARKER.name)


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """单元测试一律离线。漏打桩时立刻失败，而不是悄悄去连 bis.org 或邮件服务器。"""
    def refuse(*args, **kwargs):
        raise AssertionError(f"测试里不该联网：{args[1:] or args}")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
