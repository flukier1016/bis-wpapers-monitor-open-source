"""APScheduler 定时器：默认每周一 09:00（Asia/Shanghai）跑一次检查。

用应用内调度而非 Railway Cron，是因为仪表盘本来就要常驻运行，
放在同一个进程里可以少开一个服务、共用同一块 Volume。
"""
from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from . import config, db, pipeline
from .i18n import _

log = logging.getLogger(__name__)

# 同一时刻只允许一次检查在跑（定时任务与手动触发共用）
_run_lock = threading.Lock()
# 只读的"是否在跑"信号。刻意与 _run_lock 分开：如果用试探性 acquire 来查状态，
# 每次有人刷新仪表盘都可能恰好抢走锁，把当周的定时检查顶成 busy 而整周跳过。
_running = threading.Event()
# 人工触发的补抓，一次一件
_upkeep_lock = threading.Lock()
_scheduler: BackgroundScheduler | None = None

# 自动检查没成功（BIS 打不开、邮件没发出去）时，隔几小时再试。不试的话就要等到下一周
_RETRY_AFTER_HOURS = (1, 3, 8)
# 隔多少秒看一次钟，见 _look_at_the_clock
_LOOK_EVERY = 300


class _Weekly(CronTrigger):
    """每周检查的时刻，以 UTC 给出。

    CronTrigger 给的是当地时间。秋天把钟拨回一小时的那晚，同一个钟点有两次，而 Python 比较同一
    时区的两个时间时只看钟点，不同时区的又一律算不相等：调度器会一直算出「现在就该跑」，占着进程
    不放，整个网站跟着停住（APScheduler 3.11.0 到 3.11.4 都是这样）。所以进出都换成 UTC；
    那个钟点只取第一次。
    """

    def get_next_fire_time(self, previous_fire_time: datetime | None, now: datetime) -> datetime | None:
        when = super().get_next_fire_time(previous_fire_time, now.astimezone(timezone.utc))
        while when and when.fold and when.utcoffset() < when.replace(fold=0).utcoffset():
            when = super().get_next_fire_time(None, when.astimezone(timezone.utc) + timedelta(seconds=1))
        return when and when.astimezone(timezone.utc)


def _weekly() -> _Weekly:
    return _Weekly(day_of_week=config.CRON_DAY_OF_WEEK, hour=config.CRON_HOUR, minute=config.CRON_MINUTE, timezone=config.TIMEZONE)


def last_due(now: datetime) -> datetime | None:
    """最近一个该检查的时刻。往回看八天，每周只有一次的也一定在里面。"""
    trigger, due, when = _weekly(), None, now - timedelta(days=8)
    while (when := trigger.get_next_fire_time(None, when + timedelta(seconds=1))) and when <= now:
        due = when
    return due


def run_locked(trigger: str, *, send_email: bool = True) -> pipeline.RunResult:
    """带互斥的检查入口。已有任务在跑时立即返回，不排队。"""
    if not _run_lock.acquire(blocking=False):
        log.warning(_("A check is already running; skipped the %s trigger"), trigger)
        return pipeline.RunResult(status="busy", error=_("A check is already running."))
    _running.set()
    try:
        with db.session() as conn:
            result = pipeline.run_check(conn, trigger=trigger, send_email=send_email)
            # 基线播种后顺带回填最近若干篇详情，让仪表盘一上线就有内容
            if result.is_baseline and config.BACKFILL_RECENT > 0:
                pipeline.backfill_details(conn, config.BACKFILL_RECENT)
            # 首次启动和手动触发也要留下这一行：盯着日志的人得知道跑完了没有、结果如何
            log.info(_("Check finished (%s): %s"), trigger, result.message)
            return result
    finally:
        _running.clear()
        _run_lock.release()


def is_running() -> bool:
    """纯只读查询，不碰 _run_lock。"""
    return _running.is_set()


@contextmanager
def upkeep() -> Iterator[Callable[[], bool] | None]:
    """补抓摘要、换 PDF 链接时用，免得两路同时向 BIS 发请求。

    检查或另一件补抓在跑时给 None。否则给一个函数，每做一篇问一次：检查开始了就收手，做完的部分
    已经存下。反过来让检查等着的话，外部代发会拿到 409，那一期就发不出去。
    """
    if is_running() or not _upkeep_lock.acquire(blocking=False):
        yield None
        return
    try:
        yield is_running
    finally:
        _upkeep_lock.release()


def _job(retry: int = 0, trigger: str = "schedule") -> None:
    """自动检查：每周的，和启动时补做的。没成功就安排当天再试；下一次尝试会把没报告的论文一并带上，不会漏也不会重。"""
    try:
        if retry and config.EXTERNAL_MAILER:    # 这时只有建基线要重试。代发的请求先建好了的话，再查就会挡住它
            with db.session() as conn:
                if not db.is_empty(conn):
                    return
        result = run_locked("retry" if retry else trigger)
    except Exception:           # 例如库正被别的进程锁着：和检查失败一样，过一会儿再试
        log.exception(_("The check failed"))
        result = pipeline.RunResult(status="error")
    unsent = config.EMAIL_ENABLED and not result.delivered and (result.new_count > 0 or result.notice_failed)
    if (result.status == "ok" and not unsent) or _scheduler is None or not _scheduler.running:
        return
    if retry >= len(_RETRY_AFTER_HOURS):
        log.error(_("The check failed %d times; the next one is the regular weekly check"), retry + 1)
        return
    _try_at(datetime.now(timezone.utc) + timedelta(hours=_RETRY_AFTER_HOURS[retry]), retry + 1, trigger)
    log.warning(_("The check did not succeed; trying again in %d hours"), _RETRY_AFTER_HOURS[retry])


def _try_at(when: datetime, retry: int, trigger: str) -> None:
    if _scheduler:
        # misfire_grace_time=None：主机睡过了头也照跑，晚几小时总好过晚一周
        _scheduler.add_job(_job, "date", run_date=when, args=[retry, trigger], id="retry-bis-check", replace_existing=True,
                           misfire_grace_time=None)


def catch_up() -> None:
    """启动后补上该做而没做成的检查：库还空着就建基线；最近一个定时点之后还没成功过，就补一次。

    只看「一天之内查过没有」是不够的：周一的检查失败了、被重启打断了，或者简报没发出去，
    重启之后都要接着试，不然得等到下一周。

    外部代发模式（EXTERNAL_MAILER=true）下不补：检查由 GitHub Actions 触发。平台开了闲置休眠时，
    每周正是 prepare-digest 请求把服务叫醒，启动补跑会先抢到锁，那次请求就只能回 409。
    """
    now = datetime.now(timezone.utc)
    with db.session() as conn:
        empty = db.is_empty(conn)
        last = db.last_run(conn)
        success = db.last_success(conn)
        # 没寄出去的简报，或者「没有新论文」的通知
        waiting = config.EMAIL_ENABLED and (bool(db.unreported(conn)) or bool(
            config.MAIL_ON_EMPTY and last and last["status"] == "ok" and last["email_status"].startswith("failed")))
    if empty:
        log.info(_("The database is empty; storing the baseline"))
        _job(trigger="startup-baseline")
        return
    if config.EXTERNAL_MAILER:
        log.info(_("EXTERNAL_MAILER=true: checks are started by the external mailer; no catch-up at startup"))
        return
    due = last_due(now)
    if not waiting and success and (due is None or db.parse_utc(success) >= due):
        log.info(_("The latest weekly check was done; no catch-up at startup"))
        return
    # 查到一半就停了、或者 BIS 没给出结果的，隔满一小时再试：进程反复重启时，不该每次都把整份列表抓一遍
    again = db.parse_utc(last["started_at"]) + timedelta(hours=_RETRY_AFTER_HOURS[0]) if last and last["status"] != "ok" else now
    if again > now:
        _try_at(again, 0, "startup-catchup")
        log.info(_("The last check did not succeed; trying again at %s"), next_run_time())
        return
    log.info(_("The latest weekly check is missing or its digest was not sent; running it now"))
    _job(trigger="startup-catchup")


def _look_at_the_clock(scheduler: BackgroundScheduler) -> None:
    """调度器一觉睡到下次检查，而电脑休眠的那几小时不算在里面：醒来之后它还要把剩下的睡完，才发现已经错过了。"""
    while scheduler.running:
        time.sleep(_LOOK_EVERY)
        scheduler.wakeup()


def start(on_startup: Callable[[], Any] | None = None) -> BackgroundScheduler:
    global _scheduler
    if _scheduler and _scheduler.running:
        return _scheduler

    # 必须是 UTC：APScheduler 拿两个当地时间相减来算还要等多久，不管中间有没有换夏令时。
    # 春天那周的检查会晚一小时，秋天重复的那一小时里又会算出「现在就该跑」而空转
    scheduler = BackgroundScheduler(timezone=timezone.utc)

    if config.EXTERNAL_MAILER:
        # 由 GitHub Actions 驱动，进程内不再自己定时跑，避免两个调度器抢同一批论文
        scheduler.start()
        _scheduler = scheduler
        log.info(_("EXTERNAL_MAILER=true: the built-in weekly timer is off; the external mailer starts the checks"))
        if on_startup:
            threading.Thread(target=on_startup, daemon=True, name="startup-run").start()
        return scheduler

    scheduler.add_job(
        _job,
        _weekly(),
        id="weekly-bis-check",
        name="Weekly BIS Working Papers check",
        replace_existing=True,
        misfire_grace_time=None,        # 主机睡过了点，醒来仍要跑；睡过好几周也只跑一次
        coalesce=True,
    )
    scheduler.start()
    _scheduler = scheduler
    threading.Thread(target=_look_at_the_clock, args=[scheduler], daemon=True, name="clock").start()
    log.info(
        _("Scheduler started: %s %02d:%02d (%s)"),
        config.CRON_DAY_OF_WEEK, config.CRON_HOUR, config.CRON_MINUTE, config.TIMEZONE,
    )

    if on_startup:
        threading.Thread(target=on_startup, daemon=True, name="startup-run").start()
    return scheduler


def shutdown(timeout: float = 25.0) -> None:
    """停机时**等待**在途的检查结束。

    不等的话，进程会在"邮件已发出、reported_at 还没提交"的窗口里被砍掉，
    重启后就会把同一封简报再发一遍（启动对账能兜住，但代价是那期简报只能
    按"可能已送达"处理）。等一会儿远比事后对账干净。
    """
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
    _scheduler = None

    if _running.is_set():
        log.info(_("Waiting up to %.0f s for the running check to finish"), timeout)
        deadline = time.monotonic() + timeout
        while _running.is_set() and time.monotonic() < deadline:
            time.sleep(0.2)
        if _running.is_set():
            # 定时触发的检查会做完才退出；启动时补做的随进程一起结束
            log.warning(_("The check is still running; if it is cut off, the next start will reconcile it"))


def next_run_time() -> str:
    if config.EXTERNAL_MAILER:
        return _("Set by GitHub Actions")
    if not _scheduler:
        return _("Not started")
    times = [job.next_run_time for job in _scheduler.get_jobs() if job.next_run_time]
    if not times:
        return _("Not scheduled")
    return min(times).astimezone(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d %H:%M %Z")
