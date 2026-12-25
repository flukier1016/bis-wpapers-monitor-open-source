"""集中配置：全部通过环境变量覆盖，无需改代码。"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from . import i18n, site_defaults
from .i18n import _

load_dotenv()


def _str(name: str, default: str = "") -> str:
    """留空和没写是一回事：.env.example 照抄过来时，很多变量是「MAIL_FROM=」这样空着的。"""
    return os.getenv(name, "").strip() or default


def _wrong(name: str, value: str, default: object) -> None:
    """写错的值退回默认值，不让整个服务起不来；但要留下日志，否则没人知道自己写的没生效。"""
    logging.getLogger(__name__).error(_("%s=%s is not a valid value; using %s"), name, value, default)


_YES_NO = {"1": True, "true": True, "yes": True, "on": True, "0": False, "false": False, "no": False, "off": False}


def _bool(name: str, default: bool = False) -> bool:
    raw = _str(name)
    if raw and raw.lower() not in _YES_NO:
        _wrong(name, raw, str(default).lower())
    return _YES_NO.get(raw.lower(), default)


def _float(name: str, default: float, low: float = float("-inf"), high: float = float("inf")) -> float:
    raw = _str(name)
    try:
        value = float(raw or default)
        if low <= value <= high:
            return value
    except ValueError:
        pass
    _wrong(name, raw, default)
    return default


def _int(name: str, default: int, low: int = 0, high: int = 1_000_000) -> int:
    raw = _str(name)
    try:
        value = int(raw or default)
        if low <= value <= high:
            return value
    except ValueError:
        pass
    _wrong(name, raw, default)
    return default


def _recipients(name: str) -> list[str]:
    """一个个地址，带不带名字都行。只用空格或中文逗号隔开也认：整串当成一个地址的话，只有第一个人收得到。"""
    found = re.findall(r'(?:"[^"]*"|[^,;，；、<>"@\n]*)\s*<[^<>]*>|[^\s,;，；、]+', os.getenv(name, ""))
    return [entry.strip() for entry in found]


# ---------------------------------------------------------------- 存储
# Railway Volume 挂载点；本地开发退回到仓库内 ./data
_DATA_DIR_EXPLICIT = bool(os.getenv("DATA_DIR", "").strip())
DATA_DIR = Path(_str("DATA_DIR", "/data" if Path("/data").is_dir() else "./data")).expanduser()
DB_PATH = Path(_str("DB_PATH", str(DATA_DIR / "bis.db"))).expanduser()
EXPORT_DIR = Path(_str("EXPORT_DIR", str(DATA_DIR / "archive"))).expanduser()

# 显式配了 DATA_DIR（线上一定会配）却发现目录不存在，说明 Volume 没挂上。
# 这时**必须直接崩掉**，而不是退回容器内的临时目录 —— 后者会让状态在每次
# 重启后静默丢失，进而重新播种基线并吞掉这期间发布的所有论文。
STRICT_DATA_DIR = _bool("STRICT_DATA_DIR", _DATA_DIR_EXPLICIT)
# 基线播种过一次后会在数据目录留个记号，用来识别"卷丢了"这种情况
BASELINE_MARKER = DATA_DIR / ".baselined"

# ---------------------------------------------------------------- BIS 源
BIS_BASE = "https://www.bis.org"
# 2026-08 下旬 BIS 换了新站：列表改为服务端渲染的分页页面（每页 10 条，约 140 页），
# 论文页搬到 /publications/<slug>（slug 里不一定带刊号）。PDF 地址只能从论文页上的
# 链接取：抽查 43 篇，有 4 篇不是「论文页地址 + .pdf」。
BIS_LISTING_URL = (
    f"{BIS_BASE}/publications?series%5BBIS%20Working%20Paper%5D=BIS%20Working%20Paper"
)
BIS_SOURCE_PAGE = f"{BIS_BASE}/publications/working-paper"   # 给人看的系列首页
# 以下是旧站接口，已于 2026-08 停用（404）。只为兼容老记录和旧测试保留：
# 新站的论文页拿不到时，fetch_detail 才会退回到这里。
BIS_DOC_JSON = f"{BIS_BASE}/api/documents{{path}}.json"   # path 形如 /publ/work1369
BIS_ABSTRACT_URL = f"{BIS_BASE}{{path}}.htm"
BIS_PDF_URL = f"{BIS_BASE}{{path}}.pdf"

USER_AGENT = _str("USER_AGENT", site_defaults.USER_AGENT)
if not re.fullmatch(r"[ -~]+", USER_AGENT):          # 请求头里只能写英文字符，写中文的话一个页面都抓不到
    _wrong("USER_AGENT", USER_AGENT, site_defaults.USER_AGENT)
    USER_AGENT = site_defaults.USER_AGENT
HTTP_TIMEOUT = _int("HTTP_TIMEOUT", 30, 1)
# 对 BIS 保持礼貌：串行抓取详情页，每次间隔
FETCH_DELAY_MS = _int("FETCH_DELAY_MS", 400)
# 超时、断连、429、5xx 时重试几次，以及第一次等多少秒（之后逐次翻倍）
FETCH_RETRIES = _int("FETCH_RETRIES", 3)
FETCH_BACKOFF_SECONDS = _int("FETCH_BACKOFF_SECONDS", 2)
# 单次最多等多少秒；BIS 用 Retry-After 要求等更久时直接放弃，留给下次检查
FETCH_MAX_WAIT_SECONDS = _int("FETCH_MAX_WAIT_SECONDS", 60)
# 首次基线播种后，回填最近 N 篇的详情用于仪表盘展示（0 = 不回填）
BACKFILL_RECENT = _int("BACKFILL_RECENT", 60)
# 单次运行最多抓取的详情页数量，防止异常情况下打爆 BIS
MAX_DETAIL_FETCH = _int("MAX_DETAIL_FETCH", 120)

# 每次检查顺带重试多少篇「已随简报发出、但当时没抓到摘要」的论文
RETRY_REPORTED = _int("RETRY_REPORTED", 20)
# 多少天没有一次成功的检查就算过期（/healthz 和首页据此提示）。默认按每周一次留一天余量
STALE_AFTER_DAYS = _int("STALE_AFTER_DAYS", 8)

# ---------------------------------------------------------------- 完整性护栏
# 基线播种时列表至少要有这么多篇，否则判定为 BIS 返回了残缺响应并中止。
# BIS 实际有 1300+ 篇，正常情况下远超这个值。
MIN_BASELINE_PAPERS = _int("MIN_BASELINE_PAPERS", 500)
# 增量检查时，列表长度不得低于上次成功运行的这个比例，否则视为残缺响应。
# 若不设防，一次部分响应会让大量已知论文"消失"，下次再被当成新论文重发一遍。
MIN_LIST_RATIO = _float("MIN_LIST_RATIO", 0.9, 0, 1)

# ---------------------------------------------------------------- 调度
def _timezone(name: str, default: str = "Asia/Shanghai") -> str:
    """时区名拼错不应该让整个服务起不来 —— 退回默认值并留下日志。"""
    raw = _str(name, default)
    try:
        ZoneInfo(raw)
        return raw
    except Exception:
        _wrong(name, raw, default)
        return default


_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _weekday(name: str, default: str = "mon") -> str:
    """mon 到 sun，也可以写成 mon,thu 或 mon-fri。

    全称（Monday）照样认。数字换成名字：APScheduler 里 0 是周一，cron 里 1 才是周一，
    换过之后，日志和 /runs 页面上一眼就能看出到底是哪天。
    """
    raw = _str(name, default)
    value = re.sub(r"\b(mon|tue|wed|thu|fri|sat|sun)(?:s|nes|rs|ur)?day\b", r"\1", raw.lower())
    value = re.sub(r"[\s,;]+", ",", re.sub(r"\s*-\s*", "-", value)).strip(",")
    if re.fullmatch(r"[0-6](?:[-,][0-6])*", value):
        value = re.sub(r"\d", lambda digit: _DAYS[int(digit.group())], value)
    if value != default:
        from apscheduler.triggers.cron import CronTrigger

        try:
            read = {field.name: str(field) for field in CronTrigger(day_of_week=value).fields}["day_of_week"]
        except ValueError:
            read = ""
        if read != value:                   # 认不出的部分它不报错，只是不算：mon/thu 会变成只有周一
            _wrong(name, raw, default)
            return default
    return value


TIMEZONE = _timezone("TIMEZONE")
CRON_DAY_OF_WEEK = _weekday("CRON_DAY_OF_WEEK")
CRON_HOUR = _int("CRON_HOUR", 9, 0, 23)
CRON_MINUTE = _int("CRON_MINUTE", 0, 0, 59)
if not i18n.known(_str("UI_LANG", i18n.LANG)):
    _wrong("UI_LANG", _str("UI_LANG"), i18n.LANG)

# 服务启动时是否立刻跑一次（首次部署用来播种基线）
RUN_ON_STARTUP = _bool("RUN_ON_STARTUP", True)

# 发信由外部代发（GitHub Actions）时置 true。
# 此时**关闭进程内的每周定时器**，由代发方通过 /admin/prepare-digest 驱动整个流程。
# 不关的话两个调度器会在同一时刻抢同一批论文：进程内那次因为 Railway 封了
# SMTP 必然发信失败（论文保持未报告），紧接着代发方又跑一次检查，
# 两次运行互相干扰，runs 表也会出现看不懂的失败记录。
EXTERNAL_MAILER = _bool("EXTERNAL_MAILER", False)
# 外部代发时，控制台需要给出「去哪里发信」的入口
GITHUB_REPO = re.sub(r"^(?:https?://)?(?:www\.)?github\.com/|(?:\.git)?/*$", "", _str("GITHUB_REPO", site_defaults.GITHUB_REPO))
if not re.fullmatch(r"[\w.-]+/[\w.-]+|", GITHUB_REPO):
    _wrong("GITHUB_REPO", GITHUB_REPO, site_defaults.GITHUB_REPO or _("none"))
    GITHUB_REPO = site_defaults.GITHUB_REPO
WORKFLOW_FILE = _str("WORKFLOW_FILE", "weekly-digest.yml")

# 一次检查最多用多少秒，0 表示不限。BIS 时好时坏时，逐页重试可能拖上几个小时；
# 外部代发方只等 14 分钟，等不到就整期不发，所以那时要早点收手，没抓完的摘要下次再补
CHECK_BUDGET_SECONDS = _int("CHECK_BUDGET_SECONDS", 600 if EXTERNAL_MAILER else 3600)

# ---------------------------------------------------------------- 邮件
SMTP_HOST = _str("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = _int("SMTP_PORT", 587, 1, 65535)
SMTP_USER = _str("SMTP_USER")


_BLANKS = "[\\s\u200b\u2060\ufeff]"       # \s 已包含不换行空格和全角空格


def _smtp_password() -> str:
    """读取 SMTP 密码，并处理 Gmail 应用专用密码被连空格复制进来的情况。

    Google 把 16 位应用专用密码按 `abcd efgh ijkl mnop` 分四组显示，
    照着复制就会带上 3 个空格，而 Gmail 的 SMTP 登录不接受这种形式，
    表现为 535 认证失败 —— 排查起来很费时间，因为变量"看上去"是对的。
    从网页复制来的往往还是「不换行空格」，看着一样，smtplib 却会直接抛 UnicodeEncodeError。

    只在**恰好符合这个形状**（四组四位字母数字）时才去掉空格。
    其他邮件服务的密码可能合法地包含空格，不能一律剥离。
    """
    raw = os.getenv("SMTP_PASSWORD", "").strip()
    if re.fullmatch(rf"[A-Za-z0-9]{{4}}(?:{_BLANKS}[A-Za-z0-9]{{4}}){{3}}", raw):
        # 这里不能直接打日志：config 是在 import 阶段求值的，那时 main.py 的
        # logging.basicConfig() 还没跑，INFO 记录会被根 logger 丢掉。
        # 改为置一个标志，由启动流程在日志系统就绪后再输出。
        return re.sub(_BLANKS, "", raw)
    return raw


_RAW_SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()
SMTP_PASSWORD = _smtp_password()
# 供启动日志使用：密码是否曾以 Gmail 的分组格式提供
SMTP_PASSWORD_NORMALISED = bool(
    _RAW_SMTP_PASSWORD and _RAW_SMTP_PASSWORD != SMTP_PASSWORD
)
MAIL_FROM = _str("MAIL_FROM", SMTP_USER)
MAIL_TO = _recipients("MAIL_TO")
MAIL_SUBJECT_PREFIX = os.getenv("MAIL_SUBJECT_PREFIX", "[BIS Working Papers]").strip()         # 留空就是不要
# 没有发现新论文时是否也发一封"本次检查未发现新论文"
MAIL_ON_EMPTY = _bool("MAIL_ON_EMPTY", False)

EMAIL_ENABLED = bool(SMTP_USER and SMTP_PASSWORD and MAIL_TO)


def _mail_missing() -> list[str]:
    """想发信、却漏填了的变量。

    三项都留空才是不要邮件；填了其中一项，或者由外部代发，就是要发信的。这时把漏填的
    也当成「没配邮箱」的话，论文会直接标成已报告：简报没人收到，以后补上了也不会再发。
    密码是最容易漏的一项：.env 里引号没配对，读出来就是空的。
    """
    needed = {"MAIL_TO": MAIL_TO}
    if not EXTERNAL_MAILER:
        needed = {"SMTP_USER": SMTP_USER, "SMTP_PASSWORD": SMTP_PASSWORD, **needed}
        if not any(needed.values()):
            return []
    return [name for name, value in needed.items() if not value]


MAIL_MISSING = _mail_missing()

# ---------------------------------------------------------------- 站点
def _address(name: str) -> str:
    """网址漏写 https:// 时补上：没有它，邮件和订阅源里的链接会点不开。"""
    raw = _str(name)
    address = raw.rstrip("/")
    if address and not re.match("https?://", address, re.IGNORECASE):
        address = f"https://{address}"
    if address and not re.fullmatch(r"https?://(?:[^\s/:?#@\[\]]+|\[[\da-f:.]+\])(?::\d+)?(?:/[^\s?#]*)?", address, re.IGNORECASE):
        _wrong(name, raw, _("no address"))
        return ""
    return address


SITE_TITLE = _str("SITE_TITLE", site_defaults.SITE_TITLE)
PUBLIC_URL = _address("PUBLIC_URL")
# 只读仪表盘无需登录；/admin/* 要在 X-Admin-Token 请求头里带上这个值，不设就整个停用
ADMIN_TOKEN = _str("ADMIN_TOKEN")

# ---------------------------------------------------------------- 排序
# 规则在 app/ranking.toml。要改就复制一份到数据目录（同名），或用这个变量指向自己的文件。
RANKING_FILE = _str("RANKING_FILE")
