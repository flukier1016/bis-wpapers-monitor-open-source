"""每周检查的主流程。

一次运行做的事：
  1. 拉取 BIS 全量列表（约 140 页），并做完整性护栏检查
  2. 与库里已知的 path 求差集 —— 差集就是新论文（需求 2：绝不重复报告）
  3. 首次运行走"基线播种"：全部入库并标记为已报告，不发简报
     （否则第一次就会把 1300+ 篇历史论文当成新论文推送）
  4. 非首次运行：为**所有尚未报告**的论文补详情、打分、生成简报、发邮件、归档
  5. 落 runs / deliveries 表留痕（需求 9）

投递协议（这部分是本文件最要紧的地方）
------------------------------------------------------------------
"已报告"这个戳一旦打上，论文就永远不会再出现在简报里。所以只有在信已经交出去
（或按已送达处理）之后才能打戳：

    写归档 -> 登录邮件服务器 -> 它开口要正文时登记 deliveries(sending) 并提交 -> 交出正文 -> 成功或按已送达处理才 mark_reported

* 发信失败（SMTP 挂了、应用密码过期）-> 不打戳，下周自动重试。
* 有收件人被拒收，或交出正文后没等到回话 -> 打戳，首页和健康检查一直提示。
* 演练模式（send_email=False）-> 不打戳。
* 完全没配 SMTP -> 打戳，因为此时 Markdown 归档 + 仪表盘就是投递渠道，
  否则未配邮箱的部署会无限累积"新论文"。
* 交出正文后、打戳前进程被杀 -> 启动时 reconcile_interrupted() 看到残留的
  sending 记录，按"可能已送达"处理，避免重启后重复轰炸收件人。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import traceback
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from . import config, db, exporter, identity, mailer, ranking, scoring, search
from . import bis
from .bis import BisClient, PaperDetail, PaperStub
from .i18n import _, _n

log = logging.getLogger(__name__)


class IncompleteListing(RuntimeError):
    """BIS 返回的列表明显残缺，中止本次运行而不是照单全收。"""


@dataclass
class RunResult:
    run_id: int = 0
    status: str = "ok"                  # ok | error | busy
    is_baseline: bool = False
    listed_count: int = 0
    new_count: int = 0
    new_paths: list[str] = field(default_factory=list)
    email_status: str = ""
    delivered: bool = False
    notice_failed: bool = False         # 「没有新论文」的通知没发出去
    export_path: str = ""
    error: str = ""
    left_out: list[str] = field(default_factory=list)       # 列表上读不出来、这次没收的条目

    @property
    def message(self) -> str:
        if not self.left_out:
            return self._message()
        return self._message() + _(" Left out: {entries}").format(entries="; ".join(self.left_out))

    def _message(self) -> str:
        if self.status == "busy":
            return _("A check is already running.")
        if self.status == "error":
            return _("Check failed: {error}").format(error=self.error)
        if self.is_baseline:
            return _("Baseline complete: {count} existing papers indexed (no digest sent).").format(count=self.listed_count)
        if self.new_count == 0:
            return _("No new papers found.")
        message = _n("Found {count} new paper.", "Found {count} new papers.", self.new_count)
        if not self.delivered:
            message += _(" (delivery unconfirmed; it will be retried at the next check)")
        return message


# ---------------------------------------------------------------- 详情抓取
def fetch_and_store_detail(
    conn: sqlite3.Connection, client: BisClient, path: str, *, commit: bool = True
) -> PaperDetail:
    """抓一篇论文的详情、打分并落库。commit=False 时由调用方提交或回滚。

    只有真正拿到摘要正文才置 detail_fetched=1。仅有作者/JEL 这类元数据是不够的
    —— 那会让一篇解析失败的论文永久退出重试队列，摘要栏从此空白。
    """
    row = db.get_paper(conn, path)
    detail = client.fetch_detail(path, row["abstract_url"] if row else "")
    if not detail.has_summary:
        found = detail
        # 库里如果已经是报错页或浏览器门槛，这一页现在仍是那样时，那句不能继续留着
        if row is not None and detail.error_page and bis.stored_error(row):
            db.discard_error_text(conn, path)
        if row is not None and db.is_outdated(row):
            if detail.moved_to:                             # BIS 把它的地址跳到了别的论文，再抓也没有
                db.mark_current(conn, path)
            if row["jel_codes"] not in ("", "[]"):          # 库里的带释义，不换
                found = replace(detail, jel_codes=[])
        else:
            log.warning(_("No abstract text for %s yet; it will be retried"), path)
        # 页面可能先挂出来、正文还没上；JEL 和 PDF 链接能拿到就先存下
        db.update_partial(conn, path, found)
        if commit:
            conn.commit()
        return detail
    _store(conn, row, detail, path)
    if commit:
        conn.commit()
    return detail


_SECTIONS = ("focus", "contribution", "findings", "abstract")
_CONTENT = (*_SECTIONS, "authors", "pub_date", "jel_codes", "keywords", "topics", "pdf_url", "pdf_pages", "relevance")


def _store(conn: sqlite3.Connection, row: sqlite3.Row | None, detail: PaperDetail, path: str) -> None:
    """存下摘要并打分。库里已有内容时只补不减。

    正文以段数多的那一份为准，它缺的段落用另一份的；JEL 留着原来的，因为旧站接口给的带释义。
    """
    if row is not None and row["parser"] == db.DOUBTFUL:
        db.clear_detail(conn, path)
    elif row is not None and row["detail_fetched"]:
        stored = db.row_to_dict(row)
        texts = [{name: getattr(detail, name) for name in _SECTIONS}, {name: stored[name] for name in _SECTIONS}]
        texts.sort(key=lambda text: -sum(map(bool, text.values())))
        detail = replace(detail, **{name: texts[0][name] or texts[1][name] for name in _SECTIONS})
        known = {search.jel_code(label) for label in stored["jel_codes"]}
        detail = replace(detail, jel_codes=stored["jel_codes"] + [
            label for label in detail.jel_codes if search.jel_code(label) not in known])
    db.update_detail(conn, path, detail)
    # 重读成功但这一页没有论文 PDF 时，旧解析器存下的补充材料地址不能继续留着
    if (row is not None and db.is_outdated(row) and not detail.pdf_url
            and bis.not_paper_pdf(row["pdf_url"])):
        conn.execute(
            "UPDATE papers SET pdf_url = '', pdf_pages = NULL WHERE path = ?", (path,))
    _rank(conn, path)


def _rank(conn: sqlite3.Connection, path: str) -> None:
    """按库里存的内容打分。首次打分、暂评和重算都走这里，同一篇论文才不会算出两个分数。"""
    score = scoring.score_stored(db.row_to_dict(db.get_paper(conn, path)))
    db.update_score(conn, path, score.total, score.why, score.parts)


def _update_archive(conn: sqlite3.Connection, path: str) -> bool:
    """论文的内容变了之后，单篇归档跟着重写。基线论文和还没进过简报的没有归档，返回 False。"""
    paper = db.row_to_dict(db.get_paper(conn, path))
    if not paper["reported_at"] or paper["is_baseline"]:
        return False
    _rank(conn, path)
    exporter.write_paper(db.row_to_dict(db.get_paper(conn, path)))
    return True


def rescore(conn: sqlite3.Connection) -> int:
    """让分数和库里现有的内容、现在的规则一致，返回改了几篇。启动时、每次检查和补抓之后都调用。

    分数过期的原因很多：换了规则或界面语言、升级了打分代码，BIS 事后更正标题，后来才补上
    JEL 或页数。逐处去补容易漏，所以每次都从头核一遍（1400 篇约 0.7 秒），只写有变化的。

    还没报告的新论文即使没抓到摘要，也按标题和列表摘要暂评一个分，免得在简报里显示成
    「0 分，低」。从没评过分的旧论文不动。
    """
    changed = 0
    rows = conn.execute(
        "SELECT * FROM papers WHERE detail_fetched = 1 OR relevance_why != '' OR reported_at IS NULL"
    ).fetchall()
    for row in rows:
        score = scoring.score_stored(db.row_to_dict(row))
        if db.update_score(conn, row["path"], score.total, score.why, score.parts):
            changed += 1
    # 预览工具要按网站正在用的分档显示旧标签，而规则文件那时往往已经换成新的了
    db.set_meta(conn, "tiers", f"{ranking.current().high} {ranking.current().medium}")
    conn.commit()
    if changed:
        log.info(_("%d papers have a new score"), changed)
    return changed


def _frozen(conn: sqlite3.Connection) -> set[str]:
    """Paths whose page must not be read: a held listing, or a paper still waiting for the external mailer."""
    held = set(db.get_meta(conn, "held").split())
    if waiting := db.sending_external(conn):
        held.update(json.loads(waiting["paths"] or "[]"))
    return held


def complete_reported(
    conn: sqlite3.Connection, client: BisClient, limit: int, just_read: Sequence[str] = ()
) -> int:
    """补上几期发出去时还没有的内容，和旧版本存漏的。论文不会重发，只更新仪表盘和单篇归档。

    just_read：这次检查里刚抓过的，不必马上再问一遍。
    """
    done = 0
    held = _frozen(conn)
    waiting = [path for path in db.reported_incomplete(conn, limit + len(just_read))
               if path not in just_read and path not in held]
    for path in waiting[:max(limit, 0)]:
        if client.stopped:
            break
        done += _complete(conn, client, path)
    rescore(conn)
    if done:
        log.info(_("Completed %d stored papers"), done)
    return done


def _complete(conn: sqlite3.Connection, client: BisClient, path: str) -> bool:
    """补一篇旧论文的内容，返回有没有补到。一篇出错不影响别的；归档没写成就整篇回滚，下次重来。"""
    before = db.get_paper(conn, path)
    db.mark_tried(conn, path)
    try:
        found = fetch_and_store_detail(conn, client, path, commit=False).has_summary
        # 等 PDF、等 JEL 的那些，多半每次读到的都和上次一样：不重写归档，也不算补到了
        changed = any(before[name] != db.get_paper(conn, path)[name] for name in _CONTENT)
        if changed:
            _update_archive(conn, path)
        conn.commit()
        return found and (changed or db.is_outdated(before))
    except Exception:
        conn.rollback()
        log.exception(_("Could not complete %s"), path)
        return False


def _never() -> bool:
    return False


def backfill_details(conn: sqlite3.Connection, limit: int, interrupted: Callable[[], bool] = _never) -> int:
    """为仪表盘补齐历史论文的摘要。interrupted 见 scheduler.upkeep。"""
    held = _frozen(conn)
    paths = [path for path in db.needs_detail(conn, limit) if path not in held]
    if not paths:
        return 0
    done = 0
    with BisClient(budget=config.CHECK_BUDGET_SECONDS) as client:
        for path in paths:
            if client.stopped or interrupted():
                break
            done += _complete(conn, client, path)
    rescore(conn)
    log.info(_("Backfilled %d of %d papers"), done, len(paths))
    return done


def refresh_pdf_links(
    conn: sqlite3.Connection, limit: int, interrupted: Callable[[], bool] = _never
) -> dict[str, int]:
    """把旧站 PDF 地址换成新站论文页上的真实链接。

    2026-08 BIS 换新站后，旧的 /publ/workNNNN.pdf 会 301 到论文网页而不是 PDF，
    中文总结里「跳到 PDF 第 N 页」的链接因此失效。新地址推不出来（抽查 43 篇有 4 篇
    不是「论文页地址 + .pdf」），只能逐篇抓论文页取链接。新旧 PDF 是同一份文件
    （13 篇有总结的逐页比对过），所以页码锚点照样有效。

    已抓过摘要的论文只换 PDF 地址（和缺失的页数），不重写正文、JEL 和评分。
    还没抓过摘要的、或者摘要是旧解析器存的，反正已经打开了论文页，顺带补上。

    BIS 新站自己的数据错误也在这里收拾（cleared）：
      * 新列表里没有、旧地址又被跳到别的论文的（WP1323 -> WP1242），两个链接都清掉；
      * 论文页上只挂着「0 页」坏文件、之前被存进来的（WP1287），清掉 PDF 地址。
    可分批多次调用，直到 refreshed 为 0；remaining 是还没有可用 PDF 链接的篇数。
    """
    held = _frozen(conn)
    paths = [path for path in db.stale_pdf_paths(conn, limit) if path not in held]
    refreshed = cleared = failed = 0
    if paths:
        with BisClient(budget=config.CHECK_BUDGET_SECONDS) as client:
            for path in paths:
                if client.stopped or interrupted():
                    break
                db.mark_tried(conn, path)
                row = db.get_paper(conn, path)
                try:
                    detail = client.fetch_detail(path, row["abstract_url"])
                    if detail.moved_to:
                        db.clear_links(conn, path)
                        conn.commit()
                        cleared += 1
                        log.warning(_("%s: BIS redirects the old address to WP%s; cleared its links"), path, detail.moved_to)
                        continue
                    if not detail.pdf_url:
                        if row["pdf_pages"] == 0:
                            db.clear_pdf(conn, path)
                            conn.commit()
                            cleared += 1
                            log.warning(_("%s: cleared a broken PDF link (0 pages)"), path)
                        else:
                            failed += 1
                            log.warning(_("No usable PDF link on the paper page: %s"), path)
                        continue
                    if detail.has_summary and (not row["detail_fetched"] or db.is_outdated(row)):
                        _store(conn, row, detail, path)
                    else:
                        db.update_pdf(conn, path, detail.pdf_url, detail.pdf_pages)
                    _update_archive(conn, path)
                    conn.commit()
                    refreshed += 1
                except Exception:  # 单篇失败不应中断整批
                    conn.rollback()
                    failed += 1
                    log.exception(_("Could not refresh the PDF link: %s"), path)
        rescore(conn)           # 页数补上了，篇幅分可能跟着变
    remaining = db.count_stale_pdf(conn)
    log.info(
        _("PDF links: %d refreshed, %d broken links cleared, %d failed, %d remaining"),
        refreshed, cleared, failed, remaining,
    )
    return {"refreshed": refreshed, "cleared": cleared, "failed": failed, "remaining": remaining}


# ---------------------------------------------------------------- 护栏
def _guard_listing(conn: sqlite3.Connection, count: int, baseline: bool) -> None:
    """BIS 偶发的残缺响应必须挡住。

    放行一次残缺列表的后果是：大量已知论文这次"不在列表里"，下次又重新出现，
    届时会被当成新论文重发一遍 —— 收件箱直接被淹。
    """
    if baseline:
        if count < config.MIN_BASELINE_PAPERS:
            raise IncompleteListing(
                _("The baseline listing has only {count} papers (minimum {minimum}). BIS probably returned a partial listing, so nothing was stored.")
                .format(count=count, minimum=config.MIN_BASELINE_PAPERS)
            )
        return

    previous = conn.execute(
        "SELECT MAX(listed_count) AS n FROM runs WHERE status = 'ok' AND listed_count > 0"
    ).fetchone()["n"]
    if previous and count < previous * config.MIN_LIST_RATIO:
        raise IncompleteListing(
            _("The listing has only {count} papers, far fewer than the {previous} seen before (minimum {ratio}). BIS probably returned a partial listing, so nothing was stored.")
            .format(count=count, previous=previous, ratio=f"{config.MIN_LIST_RATIO:.0%}")
        )


# 一次检查里，已知论文最多有几篇换了刊号、几篇换成了另一篇或者另一个标题。同一天最多发过 7 篇，
# 一整批都标错一位也还算更正；再多就是列表的版面变了，照存的话整个库都会张冠李戴
MAX_MOVED = 10
MAX_REPLACED = 3


def _take_listing(conn: sqlite3.Connection, stubs: Sequence[PaperStub], notes: list[str]) -> None:
    """把列表存进库里：新论文入库，已知论文刷新标题、作者、日期和论文页地址。

    BIS 有时先把刊号或标题标错，过后再改，所以先认清哪一条是哪一篇（规则见 identity.py）：
    存下的内容跟着论文走，腾出来的刊号按新论文算。notes：要让使用者知道的问题，写进运行历史。
    """
    rows = _all_papers(conn)
    known = {key: identity.Known(row["title"], row["authors"], row["abstract_url"], row.get("pub_date") or "")
             for key, row in (rows | {key: db.row_to_dict(row) for key, row in db.parked(conn).items()}).items()}
    listed = {stub.path: _choose_twin(known.get(stub.path), stub, notes) for stub in stubs}

    found = identity.match(known, listed)
    # A digest already handed to the external mailer still names these papers. Do not park or retitle them until it confirms.
    held_for_mail: set[str] = set()
    if waiting := db.sending_external(conn):
        protected = set(json.loads(waiting["paths"] or "[]"))
        found.dropped = [path for path in found.dropped if path not in protected]
        found.retitled = [path for path in found.retitled if path not in protected]
        # Keep the handed-out row as it was. A number change still moves it; the vacated number can take the new paper.
        held_for_mail = {path for path in protected if path not in found.moves}
        held_for_mail |= {found.moves[path].path for path in protected if path in found.moves}
    replaced = found.dropped + found.retitled
    if config.MIN_LIST_RATIO > 0 and (len(found.moves) > MAX_MOVED or len(replaced) > MAX_REPLACED):
        raise IncompleteListing(
            _("{count} known papers suddenly have another number or title. BIS may have changed its layout, so nothing was stored.")
            .format(count=len(found.moves) + len(replaced)))
    for key, stub in found.moves.items():
        log.warning(_("BIS renumbered %r: %s is now %s"), stub.title, key, stub.path)
    for path in found.dropped:
        log.warning(_("%s is now another paper: %r instead of %r"), path, listed[path].title, known[path].title)
    for path in found.retitled:
        log.warning(_("%s has quite another title: %r instead of %r; its text will be read again"),
                    path, listed[path].title, known[path].title)
    if found.moves or found.dropped:
        db.renumber(conn, found.moves, found.dropped)
    db.reread(conn, found.retitled, parser=db.DOUBTFUL)

    held = _hold_ambiguous_titles(known, listed, found, notes)
    db.set_meta(conn, "held", " ".join(sorted(held)))
    listed = {path: stub for path, stub in listed.items() if path not in held and path not in held_for_mail}

    for path, stub in listed.items():
        # 刊号给了另一篇、原来那篇在基线里：多半是旧档案的更正，只换内容，不当新论文报
        old = rows[path] if path in found.dropped else None
        db.insert_stub(conn, stub, baseline=bool(old and old["is_baseline"] and stub.pub_date <= old["first_seen_at"][:10]))

    # 单篇归档跟着换，和库里的改动一起提交：写不成就整个回滚，下次重来
    fields = ("title", "authors", "pub_date", "abstract_url")
    changed = [path for path, row in _all_papers(conn).items()
               if path in rows and any(row[name] != rows[path][name] for name in fields)]
    written = {path for path in {*changed, *(stub.path for stub in found.moves.values())} if _update_archive(conn, path)}
    stale = [path for path in (*found.moves, *found.dropped) if path not in written]
    if written or stale:
        exporter.remove_papers(stale)
        exporter.write_index()


def _all_papers(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    return {row["path"]: db.row_to_dict(row) for row in conn.execute("SELECT * FROM papers")}


def _hold_ambiguous_titles(
    known: dict[str, identity.Known], listed: dict[str, PaperStub], found: identity.Matches, notes: list[str]
) -> set[str]:
    """Two listing entries share a stored title and cannot be told apart: leave them out, and do not overwrite the stored paper."""
    held: set[str] = set()
    for path, old in known.items():
        if path in found.moves or path in found.retitled:
            continue
        twins = [stub for stub in listed.values()
                 if stub.title.casefold() == old.title.casefold()
                 and (stub.path not in known or stub.path == path)]
        # Authors already tell the new papers apart from the stored one: both can be stored.
        if (len(twins) > 1 and old.authors and all(stub.authors for stub in twins)
                and not any(identity._people(old.authors) & identity._people(stub.authors) for stub in twins)):
            continue
        if len(twins) <= 1:
            continue
        held.update(stub.path for stub in twins)
        # The number was reused with another title, and this paper was not given up.
        if path not in found.dropped and path in listed and listed[path].title.casefold() != old.title.casefold():
            held.add(path)
        notes.append(_("Two listing entries share the title of {path}; both were left out until they can be told apart")
                     .format(path=path))
        log.error(_("Left out of this check: %s"), notes[-1])
    return held


def _choose_twin(old: identity.Known | None, stub: PaperStub, notes: list[str]) -> PaperStub:
    """同一刊号下有两条时，留着库里已有的那篇。另一条要是新的，可能是标错刊号的另一篇，要说出来。"""
    entries = [stub, *stub.twins]
    chosen = next((entry for entry in entries if old and identity.same_title(old, entry)), stub)
    for other in entries:
        if not identity.alike(chosen.title, other.title) and other.pub_date >= (date.today() - timedelta(days=60)).isoformat():
            notes.append(_("No {number} is listed twice; {second} was left out in favor of {first}")
                         .format(number=stub.series, first=chosen.title[:80], second=other.title[:80]))
            log.error(_("Left out of this check: %s"), notes[-1])
    return chosen


def _archive_digest(conn: sqlite3.Connection, papers: Sequence[dict[str, Any]]) -> Path:
    """写下这期简报。上一份里的论文这次还全在，就是那份没送出去：换成这份，免得归档里留下一串重复的。"""
    paths = [paper["path"] for paper in papers]
    name, *before = db.get_meta(conn, "digest").split() or [""]
    target = exporter.write_digest(papers, replaces=name if set(before) <= set(paths) else "")
    db.set_meta(conn, "digest", " ".join([target.name, *paths]))
    conn.commit()               # 接着连邮件服务器可能要几分钟；这时被杀，重来的那次也得知道有这一份
    return target


# ---------------------------------------------------------------- 主流程
def run_check(
    conn: sqlite3.Connection,
    *,
    trigger: str = "schedule",
    send_email: bool = True,
) -> RunResult:
    with BisClient(budget=config.CHECK_BUDGET_SECONDS) as client:
        result = _check(conn, client, trigger=trigger, send_email=send_email)
        if result.status == "ok" and not result.is_baseline:
            # 放在简报之后：补旧论文再慢，也不能耽误这期简报
            complete_reported(conn, client, config.RETRY_REPORTED, result.new_paths)
        return result


def _check(
    conn: sqlite3.Connection, client: BisClient, *, trigger: str, send_email: bool
) -> RunResult:
    # 同一时刻只有一次检查，所以这时还停在「进行中」的进程内投递是残局：上次信发出去之后
    # 没能记下来（例如库被别的程序锁着）。不先处理的话，同一封简报会再发一遍。
    # 外部代发停在 sending 是 prepare 和 confirm 之间的正常状态，这里不能判失败。
    db.reconcile_interrupted(conn, settle_external=False)
    run_id = db.start_run(conn, trigger)
    result = RunResult(run_id=run_id)
    try:
        baseline = db.is_empty(conn)
        result.is_baseline = baseline

        if baseline and config.BASELINE_MARKER.exists():
            # 数据目录还在、但表空了：卷被换掉或数据库被删。只能重新播种，
            # 但必须留下醒目的记录 —— 这中间发布的论文会被静默吞掉。
            log.critical(_(
                "The baseline marker exists but the paper table is empty: earlier state was lost. "
                "A new baseline will be stored, and papers published in between will not be reported."
            ))

        stubs: list[PaperStub] = client.fetch_list()
        result.listed_count = len(stubs)
        result.left_out = list(client.unreadable)
        db.set_listing(conn, run_id, result.listed_count, result.left_out)
        conn.commit()
        _guard_listing(conn, len(stubs), baseline)

        if baseline:
            for stub in stubs:
                db.insert_stub(conn, stub, baseline=True)
        else:
            _take_listing(conn, stubs, result.left_out)
            db.set_listing(conn, run_id, result.listed_count, result.left_out)
        conn.commit()

        if baseline:
            log.info(_("First run: stored %d existing papers as the baseline"), len(stubs))
            config.BASELINE_MARKER.parent.mkdir(parents=True, exist_ok=True)
            config.BASELINE_MARKER.write_text(db.utcnow(), encoding="utf-8")
            result.email_status = _("skipped (baseline; no email)")
            db.finish_run(
                conn, run_id, status="ok", listed_count=len(stubs),
                new_count=0, is_baseline=True, email_status=result.email_status,
            )
            return result

        # 为**所有**未报告的论文补详情，而不只是本次新插入的那批。
        # 上周抓详情失败、或上周发信失败留下来的论文，这次必须一并补齐，
        # 否则它们会带着空摘要被发出去。
        held = _frozen(conn)
        pending = [r["path"] for r in db.unreported(conn)
                   if r["path"] not in held and (not r["detail_fetched"] or db.is_outdated(r) or db.is_partial(r))]
        for path in pending[: config.MAX_DETAIL_FETCH]:
            if client.stopped:
                break
            try:
                fetch_and_store_detail(conn, client, path)
            except Exception:
                log.exception(_("Could not fetch details: %s"), path)

        rescore(conn)

        # 重新从库里读，拿到打分后的完整记录并按优先级排序
        rows = db.unreported(conn)
        result.new_count = len(rows)
        result.new_paths = [r["path"] for r in rows]

        if not rows:
            # 简报刚寄出去就再来一封「没有新论文」，读的人只会糊涂：手动查过一次，或者寄完就被重启，都会这样
            just_mailed = db.mailed_since(conn, datetime.now(timezone.utc) - timedelta(hours=12))
            if send_email and config.EMAIL_ENABLED and config.MAIL_ON_EMPTY and not just_mailed:
                outcome = mailer.Outcome(*mailer.send_empty_notice())
                result.email_status, result.notice_failed = outcome.status, not outcome.ok
            else:
                result.email_status = _("skipped (no new papers)")
            db.finish_run(
                conn, run_id, status="ok", listed_count=result.listed_count,
                new_count=0, email_status=result.email_status,
            )
            return result

        papers = [db.row_to_dict(r) for r in rows]

        # 1) 先落归档。归档失败就不打戳 —— 内容没留下来就不算送达。
        try:
            result.export_path = str(_archive_digest(conn, papers))
        except Exception as exc:
            log.exception(_("Could not write the Markdown archive"))
            result.export_path = f"failed: {exc}"
            result.email_status = _("aborted (archive failed; it will be retried at the next check)")
            result.error = _("Archive failed: {error}").format(error=exc)
            db.finish_run(
                conn, run_id, status="error", listed_count=result.listed_count,
                new_count=result.new_count, email_status=result.email_status,
                error=result.error, new_paths=result.new_paths,
            )
            result.status = "error"
            return result

        # 2) 发信。登录、报收件人 -> 登记并提交 -> 交出正文 -> 结算，崩溃也能被下次的对账捞回来。
        # 正文要交出去了才登记：在那之前信一定没出去，慢吞吞的服务器可以让这一段长达几分钟，
        # 这时被重启不能当成「可能已送达」。
        if not send_email:
            result.delivered = False
            result.email_status = _("skipped (no email; papers remain unreported)")
        elif config.EXTERNAL_MAILER:
            # 这个进程不发信，也就不能替代发方宣布「已送达」
            result.delivered = False
            result.email_status = _("skipped (the external mailer sends the digest; papers remain unreported)")
        elif config.MAIL_MISSING:
            # 漏填了变量，和不要邮件不是一回事：论文留着，补上之后一起发
            result.delivered = False
            result.email_status = _("not sent ({names} is not set; papers remain unreported)").format(
                names=", ".join(config.MAIL_MISSING))
        elif not config.EMAIL_ENABLED:
            # 未配邮箱：归档 + 仪表盘即为投递渠道，允许打戳
            result.delivered = True
            result.email_status = _("skipped (SMTP not configured; the archive is the delivery)")
        else:
            opened: list[int] = []

            def register() -> None:
                opened.append(db.open_delivery(conn, run_id, result.new_paths))

            outcome = mailer.Outcome(*mailer.send_digest(papers, register))
            if not opened:                      # 没走到交信那一步，也留一条失败的记录
                register()
            if outcome.ok:
                # 和下面的结算同一个事务：分两次提交的话，进程恰好死在中间就会重发一遍
                db.mark_reported(conn, result.new_paths)
            db.settle_delivery(conn, opened[0], outcome.state, outcome.status)
            result.delivered = outcome.ok
            result.email_status = outcome.status

        # 3) 交出或按已送达处理后才打戳
        if result.delivered:
            db.mark_reported(conn, result.new_paths)
            conn.commit()
        else:
            log.warning(
                _("Delivery not confirmed (%s); %d papers stay unreported and will be retried"),
                result.email_status, len(result.new_paths),
            )

        db.finish_run(
            conn, run_id, status="ok", listed_count=result.listed_count,
            new_count=result.new_count, is_baseline=False,
            email_status=result.email_status, new_paths=result.new_paths,
        )
        return result

    except Exception as exc:
        # 做了一半的改动不能随这条失败记录一起存下。信已经交出去、还没记完的不怕丢：投递账本里有
        conn.rollback()
        log.exception(_("The check failed"))
        result.status = "error"
        result.error = f"{type(exc).__name__}: {exc}"
        db.finish_run(
            conn, run_id, status="error", listed_count=result.listed_count,
            error=traceback.format_exc(),
        )
        return result
