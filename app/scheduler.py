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

# 定时检查没成功（BIS 打不开、邮件没发出去）时，隔几小时再试。不试的话就要等到下一周
_RETRY_AFTER_HOURS = (1, 3, 8)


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


def _job(retry: int = 0) -> None:
    """定时检查。没成功就安排当天再试；下一次尝试会把没报告的论文一并带上，不会漏也不会重。"""
    try:
        result = run_locked("retry" if retry else "schedule")
    except Exception:           # 例如库正被别的进程锁着：和检查失败一样，过一会儿再试
        log.exception(_("The check failed"))
        result = pipeline.RunResult(status="error")
    unsent = config.EMAIL_ENABLED and result.new_count > 0 and not result.delivered
    if (result.status == "ok" and not unsent) or _scheduler is None or not _scheduler.running:
        return
    if retry >= len(_RETRY_AFTER_HOURS):
        log.error(_("The scheduled check failed %d times; the next one is the regular weekly check"), retry + 1)
        return
    when = datetime.now(timezone.utc) + timedelta(hours=_RETRY_AFTER_HOURS[retry])
    _scheduler.add_job(_job, "date", run_date=when, args=[retry + 1], id="retry-bis-check", replace_existing=True,
                       misfire_grace_time=3600)
    log.warning(_("The scheduled check did not succeed; trying again in %d hours"), _RETRY_AFTER_HOURS[retry])


def start(on_startup: Callable[[], Any] | None = None) -> BackgroundScheduler:
    global _scheduler
    if _scheduler and _scheduler.running:
        return _scheduler

    scheduler = BackgroundScheduler(timezone=config.TIMEZONE)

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
        CronTrigger(
            day_of_week=config.CRON_DAY_OF_WEEK,
            hour=config.CRON_HOUR,
            minute=config.CRON_MINUTE,
            timezone=config.TIMEZONE,
        ),
        id="weekly-bis-check",
        name="Weekly BIS Working Papers check",
        replace_existing=True,
        misfire_grace_time=3600,   # 容器重启错过时间点时，1 小时内仍补跑
        coalesce=True,
    )
    scheduler.start()
    _scheduler = scheduler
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
            log.warning(_("The running check did not finish in time; the next start will reconcile it"))


def next_run_time() -> str:
    if config.EXTERNAL_MAILER:
        return _("Set by GitHub Actions")
    if not _scheduler:
        return _("Not started")
    times = [job.next_run_time for job in _scheduler.get_jobs() if job.next_run_time]
    if not times:
        return _("Not scheduled")
    return min(times).astimezone(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d %H:%M %Z")
