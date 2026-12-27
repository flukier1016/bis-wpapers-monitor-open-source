"""SQLite 状态层。

设计要点
  * 主键是 BIS 的 path（/publ/work1369），天然保证同一篇论文不会被重复处理。
  * reported_at 为 NULL 表示"尚未在任何一期简报中出现过"——这就是"新论文"的定义。
  * is_baseline=1 是首次部署时播种的历史论文：入库但永不进简报，
    避免第一次运行就把 1300+ 篇历史论文当成新论文推送出去。
"""
from __future__ import annotations

import html
import json
import logging
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from . import config, ranking, search
from .bis import PaperDetail, PaperStub, excerpt, plain_line
from .i18n import _
from .search import Filters

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS papers (
    path            TEXT PRIMARY KEY,
    series          TEXT NOT NULL,
    title           TEXT NOT NULL,
    authors         TEXT NOT NULL DEFAULT '[]',
    pub_date        TEXT NOT NULL DEFAULT '',
    abstract_url    TEXT NOT NULL DEFAULT '',
    pdf_url         TEXT NOT NULL DEFAULT '',
    pdf_pages       INTEGER,
    pdf_size_kb     INTEGER,
    jel_codes       TEXT NOT NULL DEFAULT '[]',
    keywords        TEXT NOT NULL DEFAULT '[]',
    focus           TEXT NOT NULL DEFAULT '',
    contribution    TEXT NOT NULL DEFAULT '',
    findings        TEXT NOT NULL DEFAULT '',
    abstract        TEXT NOT NULL DEFAULT '',
    detail_fetched  INTEGER NOT NULL DEFAULT 0,
    relevance       INTEGER NOT NULL DEFAULT 0,
    relevance_why   TEXT NOT NULL DEFAULT '',
    relevance_parts TEXT NOT NULL DEFAULT '[]', -- 得分的组成，见 scoring.Part
    first_seen_at   TEXT NOT NULL,
    reported_at     TEXT,
    is_baseline     INTEGER NOT NULL DEFAULT 0,
    teaser          TEXT NOT NULL DEFAULT '',   -- 列表卡片上的截断摘要，抓不到论文页时顶上
    topics          TEXT NOT NULL DEFAULT '[]', -- 论文页侧栏的 Topics
    detail_at       TEXT NOT NULL DEFAULT '',   -- 摘要是什么时候补上的；空：升级之前就有，不知道
    parser          TEXT NOT NULL DEFAULT '',   -- 摘要是第几版解析器存的；空：开始记版本之前的
    tried_at        TEXT NOT NULL DEFAULT ''    -- 上次没抓到内容是什么时候；空：没试过，或者抓到了
);
CREATE INDEX IF NOT EXISTS idx_papers_pub_date  ON papers(pub_date DESC);
CREATE INDEX IF NOT EXISTS idx_papers_reported  ON papers(reported_at);
CREATE INDEX IF NOT EXISTS idx_papers_detail    ON papers(detail_fetched);

CREATE TABLE IF NOT EXISTS runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    status        TEXT NOT NULL DEFAULT 'running',
    trigger       TEXT NOT NULL DEFAULT 'schedule',
    listed_count  INTEGER NOT NULL DEFAULT 0,
    new_count     INTEGER NOT NULL DEFAULT 0,
    is_baseline   INTEGER NOT NULL DEFAULT 0,
    email_status  TEXT NOT NULL DEFAULT '',
    error         TEXT NOT NULL DEFAULT '',
    new_paths     TEXT NOT NULL DEFAULT '[]',
    left_out      TEXT NOT NULL DEFAULT ''              -- 列表上读不出来、这次没收的条目
);
CREATE INDEX IF NOT EXISTS idx_runs_started ON runs(started_at DESC);

-- 投递账本：解决"邮件已发出、但标记未落库时进程被杀"导致的重复发信。
-- 协议是发信前先落一条 status='sending' 并提交；发完再改成 sent/failed。
-- 启动时若发现残留的 sending，说明上次是在发信窗口里被杀的，一律按"可能已送达"
-- 处理（宁可少发也不重复轰炸），同时留下告警。
CREATE TABLE IF NOT EXISTS deliveries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      INTEGER,
    created_at  TEXT NOT NULL,
    settled_at  TEXT,
    status      TEXT NOT NULL,      -- sending | sent | partly_sent（有人被拒收）| assumed_sent（没等到确认）| failed
    detail      TEXT NOT NULL DEFAULT '',
    paths       TEXT NOT NULL DEFAULT '[]',
    channel     TEXT NOT NULL DEFAULT 'smtp'   -- smtp（进程内发） | external（外部代发）
);
CREATE INDEX IF NOT EXISTS idx_deliveries_status ON deliveries(status);

-- 刊号给了别的论文、自己又不在列表上的论文：整行存成 JSON，等它带着新刊号回来
CREATE TABLE IF NOT EXISTS parked (id INTEGER PRIMARY KEY, paper TEXT NOT NULL);

-- 这份库自己的状态，例如数据修补做到第几版
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

# 建表之后新增的列，靠 ensure_columns 补到老库上
RUN_ADDED_COLUMNS = {"left_out": "TEXT NOT NULL DEFAULT ''"}
DELIVERY_ADDED_COLUMNS = {"channel": "TEXT NOT NULL DEFAULT 'smtp'"}
PAPER_ADDED_COLUMNS = {
    "teaser": "TEXT NOT NULL DEFAULT ''",
    "topics": "TEXT NOT NULL DEFAULT '[]'",
    "relevance_parts": "TEXT NOT NULL DEFAULT '[]'",
    "detail_at": "TEXT NOT NULL DEFAULT ''",
    "parser": "TEXT NOT NULL DEFAULT ''",
    "tried_at": "TEXT NOT NULL DEFAULT ''",
}


# 解析器的版本，按论文记。改进之后加一，旧版本存下的论文就会分批重抓一遍。
# 不能整库只记一个：退回旧版本用一阵子再升级时，中间入库的那些就认不出来了
PARSER_VERSION = "39"
# 有摘要，但是旧解析器存的：它只认 h3/h4 小标题，WP1380 这样用 h2 的只存下了一段；也不收 Topics
_OUTDATED = f"(detail_fetched = 1 AND parser != '{PARSER_VERSION}')"
# 论文页常常分几次才挂全：有时先有一段正文，过几天才有别的段落、PDF 或 JEL。缺着哪样，两个月内每次检查都再看看
_PARTS = ("abstract", "focus", "contribution", "findings", "pdf_url", "jel_codes")
_PARTIAL_DAYS = 60


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_utc(value: str) -> datetime:
    """库里存的时间 -> 带时区的 datetime。早期写入的没带时区，都是 UTC。"""
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def connect(path: Path | None = None) -> sqlite3.Connection:
    target = Path(path or config.DB_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    search.register(conn)
    return conn


def connect_read_only(path: Path) -> sqlite3.Connection:
    """给只看不改的命令行工具用。文件不存在时抛 sqlite3.OperationalError，不会新建一个空库。"""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_columns(
    conn: sqlite3.Connection, table: str, columns: dict[str, str]
) -> list[str]:
    """给已存在的表补上新增的列。

    `CREATE TABLE IF NOT EXISTS` 对已存在的表是空操作 —— 它不会补列。
    所以每加一个字段，老库启动时就会以
    `no such column` / `table X has no column named Y` 崩掉。
    这里做最轻量的迁移：比对 PRAGMA table_info 后 ALTER TABLE ADD COLUMN。
    只增不改不删，因此重复执行是安全的。
    """
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if not existing:          # 表还不存在，由 CREATE TABLE 负责
        return []
    added: list[str] = []
    for name, ddl in columns.items():
        if name not in existing:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc):
                    raise
                continue            # 同时打开这份库的另一个进程刚补上
            added.append(name)
    if added:
        log.info(_("Added columns to table %s: %s"), table, ", ".join(added))
    return added


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    ensure_columns(conn, "runs", RUN_ADDED_COLUMNS)
    ensure_columns(conn, "deliveries", DELIVERY_ADDED_COLUMNS)
    ensure_columns(conn, "papers", PAPER_ADDED_COLUMNS)
    # One external digest may wait for confirmation. An older build could leave two.
    conn.execute(
        "UPDATE deliveries SET status = 'failed', settled_at = ?,"
        " detail = CASE WHEN detail = '' THEN ? ELSE detail END"
        " WHERE status = 'sending' AND channel = 'external' AND id NOT IN ("
        " SELECT MAX(id) FROM deliveries WHERE status = 'sending' AND channel = 'external')",
        (utcnow(), "replaced by a newer external delivery"),
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_one_external_sending"
        " ON deliveries(channel) WHERE status = 'sending' AND channel = 'external'"
    )
    conn.commit()


def get_meta(conn: sqlite3.Connection, key: str) -> str:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else ""


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value),
    )


def drop_placeholders(conn: sqlite3.Connection) -> int:
    """2013 年以前的论文，旧解析器存下来的「摘要」是「Abstract of BIS Working Papers No. 162」这样一句占位文字。

    按没抓到摘要处理。parser 记成第一版：基线里从来没抓过的论文不必自动去补，这些要补（见
    reported_incomplete）。每次启动跑一遍，没有这样的记录就什么都不做。
    """
    dropped = conn.execute(
        "UPDATE papers SET abstract = '', detail_fetched = 0, parser = '1'"
        " WHERE abstract LIKE 'Abstract of BIS Working Paper%' AND length(abstract) < 60"
    ).rowcount
    conn.commit()
    return max(dropped, 0)


def tidy_texts(conn: sqlite3.Connection) -> int:
    """旧版本存下的文字按现在的规则再理一遍：摘要开头的刊号、只有作者名的「摘要」、看不见的字符。

    光改抓取层不够：读不出摘要时，库里已有的会留着（见 insert_stub）。理过的不再变，每次启动跑一遍。
    """
    changed = 0
    for row in conn.execute("SELECT path, title, authors, focus, contribution, findings, abstract, teaser FROM papers").fetchall():
        tidy = {name: plain_line(row[name]) for name in ("title", "focus", "contribution", "findings", "abstract")}
        tidy["teaser"] = excerpt(row["teaser"])
        names = [name for given in _load(row["authors"]) if (name := plain_line(given))]
        tidy["authors"] = json.dumps(names, ensure_ascii=False)
        if any(tidy[name] != row[name] for name in tidy):
            conn.execute(f"UPDATE papers SET {', '.join(f'{name} = ?' for name in tidy)} WHERE path = ?", (*tidy.values(), row["path"]))
            changed += 1
    conn.commit()
    return changed


def _load(value: str | None) -> list[Any]:
    try:
        return json.loads(value or "[]")
    except (json.JSONDecodeError, TypeError):
        return []


@contextmanager
def session(path: Path | None = None) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        init(conn)
        yield conn
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------- 写入
def is_empty(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM papers LIMIT 1").fetchone() is None


def insert_stub(conn: sqlite3.Connection, stub: PaperStub, *, baseline: bool) -> None:
    """插入一条新发现的论文。

    已存在时只刷新列表级字段（标题/作者/日期/论文页地址/截断摘要）—— BIS 事后更正标题的
    情况确实存在，2026-08 换新站后论文页地址也全变了；抓来的摘要、评分、reported_at 等
    状态字段一律保持不动。
    """
    conn.execute(
        """
        INSERT INTO papers (path, series, title, authors, pub_date,
                            abstract_url, pdf_url, first_seen_at, is_baseline,
                            reported_at, teaser)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(path) DO UPDATE SET
            title    = CASE WHEN excluded.title != ''
                            THEN excluded.title ELSE papers.title END,
            authors  = CASE WHEN excluded.authors != '[]'
                            THEN excluded.authors ELSE papers.authors END,
            pub_date = CASE WHEN excluded.pub_date != ''
                            THEN excluded.pub_date ELSE papers.pub_date END,
            abstract_url = CASE WHEN excluded.abstract_url != ''
                                THEN excluded.abstract_url ELSE papers.abstract_url END,
            teaser   = CASE WHEN excluded.teaser != ''
                            THEN excluded.teaser ELSE papers.teaser END
        """,
        (
            stub.path,
            stub.series,
            stub.title,
            json.dumps(stub.authors, ensure_ascii=False),
            stub.pub_date,
            stub.abstract_url,
            stub.pdf_url,
            utcnow(),
            1 if baseline else 0,
            # 基线论文视为"已报告"，这样永远不会出现在简报里
            utcnow() if baseline else None,
            stub.teaser,
        ),
    )


def parked(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    return {f"parked {row['id']}": json.loads(row["paper"]) for row in conn.execute("SELECT * FROM parked ORDER BY id")}


def renumber(conn: sqlite3.Connection, moves: dict[str, PaperStub], dropped: Sequence[str]) -> None:
    """moves：原来的 path（或者 parked 里的名字）-> 它现在在列表上的条目。

    dropped：刊号给了别的论文、自己又不在列表上的，先收进 parked。
    """
    for path in dropped:
        conn.execute("INSERT INTO parked (paper) VALUES (?)", (json.dumps(dict(get_paper(conn, path)), ensure_ascii=False),))
        conn.execute("DELETE FROM papers WHERE path = ?", (path,))
    # 两篇可能互换刊号，直接改会撞上主键，所以先挪到临时名下
    waiting = parked(conn)
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(papers)")}
    for path in moves:
        if paper := waiting.get(path):
            paper = {name: value for name, value in paper.items() if name in columns} | {"path": f"moving {path}"}
            conn.execute(f"INSERT INTO papers ({', '.join(paper)}) VALUES ({', '.join('?' * len(paper))})", list(paper.values()))
            conn.execute("DELETE FROM parked WHERE 'parked ' || id = ?", (path,))
        else:
            conn.execute("UPDATE papers SET path = 'moving ' || path WHERE path = ?", (path,))
    conn.executemany("UPDATE papers SET path = ?, series = ? WHERE path = 'moving ' || ?",
                     [(stub.path, stub.series, path) for path, stub in moves.items()])
    reread(conn, [stub.path for stub in moves.values()])

    # 记着这些论文的地方一起改：最近一期简报、还没确认的投递、没送出去的那份归档
    now = {path: "" for path in dropped} | {path: stub.path for path, stub in moves.items()}
    for table, column in (("runs", "new_paths"), ("deliveries", "paths")):
        for row in conn.execute(f"SELECT id, {column} AS paths FROM {table} WHERE {column} != '[]'").fetchall():
            paths = json.loads(row["paths"])
            if not now.keys().isdisjoint(paths):
                paths = [now.get(path, path) for path in paths if now.get(path, path)]
                conn.execute(f"UPDATE {table} SET {column} = ? WHERE id = ?", (json.dumps(paths), row["id"]))
    set_meta(conn, "digest", " ".join(filter(None, (now.get(word, word) for word in get_meta(conn, "digest").split()))))


DOUBTFUL = "?"


def reread(conn: sqlite3.Connection, paths: Iterable[str], *, parser: str = "") -> None:
    """论文页换了，摘要和 PDF 地址要重抓一次。抓到之前留着现有的；基线里本来就没抓过的不用管。

    parser=DOUBTFUL：连现有的内容是不是这一篇的都不敢说，抓到新的就整个换掉，不和旧的拼在一起。
    """
    conn.executemany("UPDATE papers SET parser = ?, tried_at = '' WHERE path = ? AND (detail_fetched = 1 OR is_baseline = 0)",
                     [(parser, path) for path in paths])


def discard_error_text(conn: sqlite3.Connection, path: str) -> None:
    """旧解析器把报错页存成了摘要。清掉那几段，下次检查再抓真正的正文。"""
    conn.execute(
        "UPDATE papers SET focus = '', contribution = '', findings = '', abstract = '',"
        " detail_fetched = 0 WHERE path = ?",
        (path,),
    )


def clear_detail(conn: sqlite3.Connection, path: str) -> None:
    conn.execute(
        "UPDATE papers SET focus = '', contribution = '', findings = '', abstract = '', jel_codes = '[]', keywords = '[]',"
        " topics = '[]', pdf_pages = NULL, pdf_size_kb = NULL, pdf_url = '' WHERE path = ?", (path,))


def update_detail(
    conn: sqlite3.Connection,
    path: str,
    detail: PaperDetail,
    *,
    relevance: int = 0,
    relevance_why: str = "",
) -> None:
    """存下一篇论文的摘要和元数据。页面这次没给的元数据保留原值：侧栏偶尔会缺。"""
    conn.execute(
        """
        UPDATE papers SET
            focus = ?, contribution = ?, findings = ?, abstract = ?,
            jel_codes = CASE WHEN ? != '[]' THEN ? ELSE jel_codes END,
            keywords  = CASE WHEN ? != '[]' THEN ? ELSE keywords END,
            topics    = CASE WHEN ? != '[]' THEN ? ELSE topics END,
            pdf_pages = COALESCE(?, pdf_pages), pdf_size_kb = COALESCE(?, pdf_size_kb),
            authors = CASE WHEN authors IN ('', '[]') THEN ? ELSE authors END,
            pub_date = CASE WHEN pub_date = '' THEN ? ELSE pub_date END,
            pdf_url = CASE WHEN ? != '' THEN ? ELSE pdf_url END,
            relevance = ?, relevance_why = ?, relevance_parts = '[]',
            detail_at = CASE WHEN detail_fetched = 0 OR (abstract = '' AND ? != '') THEN ? ELSE detail_at END,
            detail_fetched = 1, parser = ?, tried_at = ''
        WHERE path = ?
        """,
        (
            detail.focus,
            detail.contribution,
            detail.findings,
            detail.abstract,
            *[json.dumps(values, ensure_ascii=False)
              for values in (detail.jel_codes, detail.keywords, detail.topics) for _twice in range(2)],
            detail.pdf_pages,
            detail.pdf_size_kb,
            # 作者和日期以列表为准，列表缺了才用论文页上的
            json.dumps(detail.authors, ensure_ascii=False),
            detail.pub_date,
            # 新站的 PDF 地址只能从论文页上拿；旧站接口不给，保留原值
            detail.pdf_url,
            detail.pdf_url,
            relevance,
            relevance_why,
            detail.abstract,
            utcnow(),
            PARSER_VERSION,
            path,
        ),
    )


def mark_tried(conn: sqlite3.Connection, path: str) -> None:
    """动手抓之前先记一笔，抓到了再由 update_detail、update_pdf 清掉。

    补抓每次只做一批，没抓到的排到没试过的后面；不然总也抓不到的那几篇会一直占着位置。
    """
    conn.execute("UPDATE papers SET tried_at = ? WHERE path = ?", (utcnow(), path))
    conn.commit()


def is_outdated(paper: sqlite3.Row) -> bool:
    return bool(paper["detail_fetched"]) and paper["parser"] != PARSER_VERSION


def is_partial(paper: sqlite3.Row) -> bool:
    """有正文了，但还缺着别的部分，而且是最近两个月才见到的。"""
    return paper["first_seen_at"] > _partial_since() and any(paper[name] in ("", "[]") for name in _PARTS)


def _partial_since() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=_PARTIAL_DAYS)).isoformat()


def mark_current(conn: sqlite3.Connection, path: str) -> None:
    """旧解析器存的这篇，重抓也拿不到更好的内容：照原样留着，不再每次都试。"""
    conn.execute("UPDATE papers SET parser = ? WHERE path = ?", (PARSER_VERSION, path))


def update_partial(conn: sqlite3.Connection, path: str, detail: PaperDetail) -> None:
    """论文页已经挂出来、正文却还没有：先存下 JEL、Topics 和 PDF 链接。

    detail_fetched 保持 0，下次检查继续补正文。已有的值不会被空值盖掉，
    列表上的短摘要也优先于页面元数据里的。
    """
    found: dict[str, Any] = {
        "jel_codes": json.dumps(detail.jel_codes, ensure_ascii=False) if detail.jel_codes else "",
        "keywords": json.dumps(detail.keywords, ensure_ascii=False) if detail.keywords else "",
        "topics": json.dumps(detail.topics, ensure_ascii=False) if detail.topics else "",
        "pdf_url": detail.pdf_url,
        "pdf_pages": detail.pdf_pages,
    }
    found = {column: value for column, value in found.items() if value}
    if found:
        assignments = ", ".join(f"{column} = ?" for column in found)
        conn.execute(f"UPDATE papers SET {assignments} WHERE path = ?", (*found.values(), path))
    if detail.teaser:
        conn.execute("UPDATE papers SET teaser = ? WHERE path = ? AND teaser = ''", (detail.teaser, path))


def update_score(
    conn: sqlite3.Connection, path: str, relevance: int, why: str, parts: Sequence[Any] = ()
) -> bool:
    """存下得分和它的组成；和原来一样就不写。返回有没有变化。"""
    values = (relevance, why, json.dumps(parts, ensure_ascii=False))
    return conn.execute(
        "UPDATE papers SET relevance = ?, relevance_why = ?, relevance_parts = ?"
        " WHERE path = ? AND (relevance, relevance_why, relevance_parts) IS NOT (?, ?, ?)",
        (*values, path, *values),
    ).rowcount > 0


def mark_reported(conn: sqlite3.Connection, paths: Sequence[str]) -> None:
    if not paths:
        return
    stamp = utcnow()
    conn.executemany(
        "UPDATE papers SET reported_at = ? WHERE path = ? AND reported_at IS NULL",
        [(stamp, p) for p in paths],
    )
    if not set(paths).isdisjoint(get_meta(conn, "digest").split()):
        set_meta(conn, "digest", "")            # 这份归档送出去了，以后不能再被换掉


# ---------------------------------------------------------------- 读取
def unreported(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            """
            SELECT * FROM papers
            WHERE reported_at IS NULL AND is_baseline = 0
            ORDER BY relevance DESC, pub_date DESC, CAST(series AS INTEGER) DESC
            """
        )
    )


def reported_incomplete(conn: sqlite3.Connection, limit: int) -> list[str]:
    """不会再进简报、但内容还缺着的论文，只补仪表盘和归档。

    一类是随简报发出时没有摘要，或者还缺别的部分的（见 _PARTS）。
    另一类是旧解析器存漏的，包括基线里的。两类轮流排，哪一类抓不动都不耽误另一类。
    """
    return [
        row["path"]
        for row in conn.execute(
            f"""
            SELECT path, sent, ROW_NUMBER() OVER (
                PARTITION BY sent ORDER BY tried_at, pub_date DESC, CAST(series AS INTEGER) DESC) AS turn
            FROM (SELECT *, is_baseline = 0 AND (detail_fetched = 0 OR (first_seen_at > ?
                                AND ({" OR ".join(f"{name} IN ('', '[]')" for name in _PARTS)}))) AS sent
                  FROM papers WHERE reported_at IS NOT NULL)
            WHERE sent OR {_OUTDATED} OR (detail_fetched = 0 AND parser != '')
            ORDER BY turn, sent DESC LIMIT ?
            """,
            (_partial_since(), max(limit, 0)),
        )
    ]


# 旧站 PDF 地址 /publ/workNNNN.pdf 在 2026-08 换新站后 301 到论文网页，而不是 PDF
_LEGACY_PDF_LIKE = "%/publ/work%.pdf"
# 换站后每次检查都会把论文页地址换成新站的；还留着旧站 .htm 的，是新列表里已经没有的论文
_LEGACY_PAGE_LIKE = "%/publ/work%.htm"


def _stale_pdf_filter() -> tuple[str, tuple[str, ...]]:
    """PDF 地址为空、还是旧站的、或是 BIS 标着「0 页」的坏链接，且还有论文页地址可去取。"""
    return (
        "(p.pdf_url = '' OR p.pdf_url LIKE ? OR p.pdf_pages = 0)"
        " AND (p.abstract_url LIKE ? OR p.abstract_url LIKE ?)",
        (_LEGACY_PDF_LIKE, f"{config.BIS_BASE}/publications/%", _LEGACY_PAGE_LIKE),
    )


def stale_pdf_paths(conn: sqlite3.Connection, limit: int) -> list[str]:
    """需要刷新 PDF 地址的论文，按优先级排序；试过却没拿到的在最后。

    有中文深度总结的排最前：总结里「跳到 PDF 第 N 页」的链接全靠它。
    其次是已抓过摘要的（仪表盘上点得最多），再按发布日期倒序。
    """
    where, params = _stale_pdf_filter()
    has_summaries = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'summaries'"
    ).fetchone() is not None
    summary_first = "(p.series IN (SELECT series FROM summaries)) DESC," if has_summaries else ""
    return [
        row["path"]
        for row in conn.execute(
            f"""
            SELECT p.path FROM papers p
            WHERE {where}
            ORDER BY p.tried_at, {summary_first} p.detail_fetched DESC,
                     p.pub_date DESC, CAST(p.series AS INTEGER) DESC
            LIMIT ?
            """,
            (*params, max(limit, 0)),
        )
    ]


def count_stale_pdf(conn: sqlite3.Connection) -> int:
    where, params = _stale_pdf_filter()
    return conn.execute(f"SELECT COUNT(*) AS n FROM papers p WHERE {where}", params).fetchone()["n"]


def update_pdf(
    conn: sqlite3.Connection, path: str, pdf_url: str, pdf_pages: int | None
) -> None:
    """只换 PDF 地址；页数原来没有才补上。摘要、JEL、评分一律不动。"""
    conn.execute(
        "UPDATE papers SET pdf_url = ?, pdf_pages = COALESCE(pdf_pages, ?), tried_at = '' WHERE path = ?",
        (pdf_url, pdf_pages, path),
    )


def clear_pdf(conn: sqlite3.Connection, path: str) -> None:
    """清掉一个坏 PDF 链接（以及随之存进来的「0 页」）。网页上会退回显示论文页。"""
    conn.execute(
        "UPDATE papers SET pdf_url = '', pdf_pages = NULLIF(pdf_pages, 0) WHERE path = ?",
        (path,),
    )


def clear_links(conn: sqlite3.Connection, path: str) -> None:
    """论文页和 PDF 链接都清掉：BIS 新站不再列出这篇，旧地址又跳到了别的论文。"""
    conn.execute(
        "UPDATE papers SET abstract_url = '', pdf_url = '', pdf_pages = NULLIF(pdf_pages, 0)"
        " WHERE path = ?",
        (path,),
    )


def needs_detail(conn: sqlite3.Connection, limit: int) -> list[str]:
    """没有摘要的，和旧解析器存下的，新的在前；试过却没抓到的在最后。"""
    return [
        row["path"]
        for row in conn.execute(
            f"""
            SELECT path FROM papers
            WHERE detail_fetched = 0 OR {_OUTDATED}
            ORDER BY tried_at, pub_date DESC, CAST(series AS INTEGER) DESC
            LIMIT ?
            """,
            (max(limit, 0),),
        )
    ]


_ORDERINGS = {
    "date": "pub_date DESC, CAST(series AS INTEGER) DESC",
    "relevance": "relevance DESC, pub_date DESC, CAST(series AS INTEGER) DESC",
    # 订阅源用：BIS 偶尔补挂旧日期的论文，按发布日排会沉下去，订阅的人就看不到
    "arrival": "CASE WHEN is_baseline = 1 THEN pub_date ELSE substr(first_seen_at, 1, 10) END DESC,"
               " pub_date DESC, CAST(series AS INTEGER) DESC",
}


def list_papers(
    conn: sqlite3.Connection, filters: Filters = Filters(), *, limit: int = 50, offset: int = 0
) -> list[sqlite3.Row]:
    where, args = filters.where()
    return conn.execute(
        f"SELECT * FROM papers WHERE 1=1{where} ORDER BY {_ORDERINGS[filters.sort]} LIMIT ? OFFSET ?",
        [*args, limit, offset],
    ).fetchall()


def count_papers(conn: sqlite3.Connection, filters: Filters = Filters()) -> int:
    where, args = filters.where()
    return int(conn.execute(f"SELECT COUNT(*) AS n FROM papers WHERE 1=1{where}", args).fetchone()["n"])


def facets(conn: sqlite3.Connection, filters: Filters = Filters()) -> dict[str, dict[str, int]]:
    """筛选框和按钮上的篇数：其余条件不变、只换这一项，会看到几篇。

    全库的篇数在这里会误导人：在 2005 年的结果里，「有摘要 300」点进去是空的。
    """
    def counted(key: str, names: str, source: str = "", only: str = "", order: str = "1") -> dict[str, int]:
        where, args = replace(filters, **{key: ""}).where()
        rows = conn.execute(
            f"SELECT {names} AS name, COUNT(*) AS n FROM papers{source} WHERE 1=1{only}{where} GROUP BY 1 ORDER BY {order}", args
        )
        found = {row["name"]: row["n"] for row in rows}
        chosen = getattr(filters, key)
        if chosen and chosen.casefold() not in {name.casefold() for name in found}:
            found[chosen] = 0                   # 选中的那一项即使没有结果也要留在框里
        return found

    rules = ranking.current()
    where, args = replace(filters, view="").where()
    views = conn.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(detail_fetched), 0) AS scored,"
        " COALESCE(SUM(EXISTS (SELECT 1 FROM summaries s WHERE s.series = papers.series)), 0) AS zh"
        f" FROM papers WHERE 1=1{where}", args
    ).fetchone()
    return {
        "years": counted("year", "substr(pub_date, 1, 4)", only=" AND pub_date GLOB '[0-9][0-9][0-9][0-9]*'", order="1 DESC"),
        "topics": counted(
            "topic", "t.value", order="1 COLLATE NOCASE",
            source=", json_each(CASE WHEN json_valid(papers.topics) THEN papers.topics ELSE '[]' END) t",
        ),
        "tiers": {
            "high": 0, "medium": 0, "low": 0,
            **counted(
                "tier", f"CASE WHEN relevance >= {rules.high} THEN 'high' WHEN relevance >= {rules.medium} THEN 'medium' ELSE 'low' END",
                only=f" AND {search.SCORED}",
            ),
        },
        "views": dict(views),
    }


def get_paper(conn: sqlite3.Connection, path: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM papers WHERE path = ?", (path,)).fetchone()


def stats(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT COUNT(*) AS total,
               SUM(detail_fetched) AS with_detail,
               SUM(CASE WHEN is_baseline = 0 THEN 1 ELSE 0 END) AS discovered,
               MAX(pub_date) AS latest_date
        FROM papers
        """
    ).fetchone()
    return {
        "total": row["total"] or 0,
        "with_detail": row["with_detail"] or 0,
        "discovered": row["discovered"] or 0,
        "latest_date": row["latest_date"] or "-",
    }


# ---------------------------------------------------------------- 运行记录
def start_run(conn: sqlite3.Connection, trigger: str) -> int:
    cur = conn.execute(
        "INSERT INTO runs (started_at, trigger) VALUES (?, ?)", (utcnow(), trigger)
    )
    conn.commit()
    return int(cur.lastrowid)


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    status: str,
    listed_count: int = 0,
    new_count: int = 0,
    is_baseline: bool = False,
    email_status: str = "",
    error: str = "",
    new_paths: Sequence[str] = (),
) -> None:
    conn.execute(
        """
        UPDATE runs SET finished_at = ?, status = ?, listed_count = ?, new_count = ?,
                        is_baseline = ?, email_status = ?, error = ?, new_paths = ?
        WHERE id = ?
        """,
        (
            utcnow(),
            status,
            listed_count,
            new_count,
            1 if is_baseline else 0,
            email_status,
            error[:2000],
            json.dumps(list(new_paths), ensure_ascii=False),
            run_id,
        ),
    )
    conn.commit()


def set_listing(conn: sqlite3.Connection, run_id: int, listed_count: int, left_out: Sequence[str]) -> None:
    """列表一读完就记下：检查到一半被停掉的话，运行记录里也看得出读到了哪一步。"""
    conn.execute("UPDATE runs SET listed_count = ?, left_out = ? WHERE id = ?", (listed_count, "; ".join(left_out), run_id))


def recent_runs(conn: sqlite3.Connection, limit: int = 20) -> list[sqlite3.Row]:
    return list(
        conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))
    )


def last_run(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """最近一次已结束的运行。

    注意 'interrupted' 也算已结束 —— 否则一次被杀掉的运行会永远隐身，
    启动时看不出上次只做了一半，进程反复重启时就会每次都把整份列表再抓一遍。
    """
    return conn.execute(
        "SELECT * FROM runs WHERE status != 'running' ORDER BY id DESC LIMIT 1"
    ).fetchone()


_MAILED_RUNS = "SELECT run_id FROM deliveries WHERE status IN ('sent', 'partly_sent', 'assumed_sent')"


def last_digest_run(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """最近一次有新论文的运行。没有新论文的那几周不算，否则「最近一期」会变成空的。

    信交出去之后才被停掉、或者才出错的那次也算：不会再寄第二遍，这里要能看到是哪几篇。
    """
    return conn.execute(
        f"SELECT * FROM runs WHERE new_paths != '[]' AND (status = 'ok' OR id IN ({_MAILED_RUNS}))"
        " ORDER BY id DESC LIMIT 1"
    ).fetchone()


def latest_digest(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], str]:
    """最近一期简报里的论文（按优先级排好）和那次检查的完成时间。还没有过就是空列表。"""
    run = last_digest_run(conn)
    paths = json.loads(run["new_paths"] or "[]") if run else []
    papers = [row_to_dict(row) for path in paths if (row := get_paper(conn, path))]
    papers.sort(key=lambda paper: -paper["relevance"])
    return papers, (run["finished_at"] or "") if run else ""


def last_success(conn: sqlite3.Connection) -> str:
    """最近一次成功检查的完成时间（UTC，ISO 格式），从没成功过就是空串。"""
    row = conn.execute(
        "SELECT finished_at FROM runs WHERE status = 'ok' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return (row["finished_at"] or "") if row else ""


# ---------------------------------------------------------------- 投递账本
def open_delivery(
    conn: sqlite3.Connection,
    run_id: int,
    paths: Sequence[str],
    *,
    channel: str = "smtp",
) -> int:
    """发信前登记，并立刻提交 —— 提交动作本身就是崩溃恢复的依据。

    没提交成的要撤掉：留在事务里的话，下一次提交会把它一起存下，重启后就被当成「可能已送达」。
    """
    conn.commit()                       # 前面的改动先存好，撤的时候只撤这一行
    try:
        cur = conn.execute(
            "INSERT INTO deliveries (run_id, created_at, status, paths, channel)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                run_id,
                utcnow(),
                "sending",
                json.dumps(list(paths), ensure_ascii=False),
                channel,
            ),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        # Two prepares raced. Hand back the delivery that is already waiting.
        if channel == "external" and (row := sending_external(conn)):
            return int(row["id"])
        raise
    except sqlite3.Error:
        conn.rollback()
        raise
    return int(cur.lastrowid)


def get_delivery(conn: sqlite3.Connection, delivery_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM deliveries WHERE id = ?", (delivery_id,)
    ).fetchone()


def settle_delivery(
    conn: sqlite3.Connection, delivery_id: int, status: str, detail: str = ""
) -> None:
    conn.execute(
        "UPDATE deliveries SET status = ?, detail = ?, settled_at = ? WHERE id = ?",
        (status, detail[:1000], utcnow(), delivery_id),
    )
    conn.commit()


def last_delivery(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM deliveries ORDER BY id DESC LIMIT 1").fetchone()


def sending_external(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """The digest the external mailer still has to confirm, if there is one."""
    return conn.execute(
        "SELECT * FROM deliveries WHERE status = 'sending' AND channel = 'external' ORDER BY id DESC LIMIT 1"
    ).fetchone()


def unreported_paths(conn: sqlite3.Connection, delivery: sqlite3.Row) -> list[str]:
    """Paths of this delivery whose papers are still waiting to be reported."""
    found = []
    for path in json.loads(delivery["paths"] or "[]"):
        paper = get_paper(conn, path)
        if paper is not None and paper["reported_at"] is None:
            found.append(path)
    return found


def waiting_external(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """The external digest that still has unreported papers. Already reported papers are taken off the row."""
    close_reported_external(conn)
    row = sending_external(conn)
    if row is None or has_unreported(conn, row):
        return row
    settle_delivery(conn, row["id"], "sent", "The papers of this digest were already reported")
    return None


def close_reported_external(conn: sqlite3.Connection) -> None:
    """Close an external delivery whose papers a late confirmation has already marked.

    A newer delivery can also hold a paper that is still unreported. Those papers stay; the reported ones come off.
    """
    for row in conn.execute("SELECT * FROM deliveries WHERE status = 'sending' AND channel = 'external'").fetchall():
        left = unreported_paths(conn, row)
        paths = json.loads(row["paths"] or "[]")
        if not left:
            settle_delivery(conn, row["id"], "sent", "The papers of this digest were already reported")
        elif left != paths:
            conn.execute("UPDATE deliveries SET paths = ? WHERE id = ?",
                         (json.dumps(left, ensure_ascii=False), row["id"]))


def mailed_since(conn: sqlite3.Connection, moment: datetime) -> bool:
    """这之后寄出过简报没有。"""
    return conn.execute(
        "SELECT 1 FROM deliveries WHERE status IN ('sent', 'partly_sent', 'assumed_sent') AND created_at >= ? LIMIT 1",
        (moment.isoformat(timespec="seconds"),),
    ).fetchone() is not None


def has_unreported(conn: sqlite3.Connection, delivery: sqlite3.Row) -> bool:
    """这次投递里还有没有没报告的论文。发信失败之后停用了邮箱、改由归档算送达的话，就没有了。"""
    return conn.execute(
        "SELECT 1 FROM papers WHERE reported_at IS NULL"
        " AND path IN (SELECT value FROM json_each(?)) LIMIT 1", (delivery["paths"] or "[]",)
    ).fetchone() is not None


def set_email_status(conn: sqlite3.Connection, run_id: int, status: str) -> None:
    """外部代发的结果是检查结束之后才知道的，补记到那次检查上。"""
    conn.execute("UPDATE runs SET email_status = ? WHERE id = ?", (status, run_id))


def stuck_deliveries(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM deliveries WHERE status = 'sending'"))


def repair_html_entities(conn: sqlite3.Connection) -> int:
    """把库里残留的 HTML 实体解码掉。

    抓取层早期没做 html.unescape，姓名和标题以 `Adam Ger&#353;l` 的形式落了库。
    页面上直接显示成实体码，导出的 BibTeX 更糟：& 和 # 是 LaTeX 保留字符，
    条目编译不过。抓取层已修，但已有的 1369 行要靠这里补救。

    幂等：解码后不含 `&#` 就不再改动，所以每次启动跑一遍没有副作用。
    """
    rows = conn.execute(
        "SELECT path, title, authors FROM papers"
        " WHERE title LIKE '%&#%' OR title LIKE '%&amp;%'"
        "    OR authors LIKE '%&#%' OR authors LIKE '%&amp;%'"
    ).fetchall()
    if not rows:
        return 0

    fixed = 0
    for row in rows:
        title = html.unescape(row["title"] or "")
        try:
            names = [html.unescape(n) for n in json.loads(row["authors"] or "[]")]
        except (json.JSONDecodeError, TypeError):
            names = []
        conn.execute(
            "UPDATE papers SET title = ?, authors = ? WHERE path = ?",
            (title, json.dumps(names, ensure_ascii=False), row["path"]),
        )
        fixed += 1
    conn.commit()
    log.info(_("Decoded HTML entities in %d records"), fixed)
    return fixed


def reconcile_interrupted(conn: sqlite3.Connection, *, settle_external: bool = True) -> dict[str, int]:
    """启动时清理上次进程被杀留下的残局。

    1. 卡在 'running' 的运行 -> 'interrupted'，让 last_run 能看见它。
    2. 卡在 'sending' 的投递 -> 'assumed_sent'，并把其中的论文标记为已报告。
       宁可漏发一封，也不要在重启后把同一封简报重复轰炸给收件人；
       论文本身仍在仪表盘和 Markdown 归档里，内容不会丢。

    settle_external=False：检查进行中不要动外部代发还在等确认的那一条。
    那不是残局，是 prepare 和 confirm 之间的正常状态。
    """
    runs_fixed = conn.execute(
        "UPDATE runs SET status = 'interrupted', finished_at = ?,"
        " error = CASE WHEN error = '' THEN ? ELSE error END"
        " WHERE status = 'running'",
        (utcnow(), _("The process was stopped during the check")),
    ).rowcount

    papers_settled = 0
    external_failed = 0
    for row in stuck_deliveries(conn):
        try:
            paths = json.loads(row["paths"] or "[]")
        except (json.JSONDecodeError, TypeError):
            paths = []

        if (row["channel"] or "smtp") == "external":
            if not settle_external:
                continue
            # 外部代发（GitHub Actions）没有回调确认，说明它没发成功、
            # 或者发了但确认失败。这里判为失败让下周重试：
            # 偶尔重复一封，远好过静默漏掉一整周。
            # 这与进程内发信相反——那边邮件很可能已经出去了。
            # 如果只是确认来晚了（本服务恰好在中间重启），confirm-delivery 仍会照样标记
            external_failed += 1
            conn.execute(
                "UPDATE deliveries SET status = 'failed', settled_at = ?, detail = ? WHERE id = ?",
                (utcnow(),
                 _("The external mailer did not confirm; treated as not delivered and retried at the next check"),
                 row["id"]),
            )
            set_email_status(conn, row["run_id"] or 0, _("failed: not confirmed by the external mailer"))
            continue

        mark_reported(conn, paths)
        papers_settled += len(paths)
        conn.execute(
            "UPDATE deliveries SET status = 'assumed_sent', settled_at = ?, detail = ? WHERE id = ?",
            (utcnow(), _("probably sent (the process was stopped while sending)"), row["id"]),
        )
        log.warning(_("The process was stopped while sending these papers; they count as delivered, but may not have arrived: %s"),
                    ", ".join(f"No {path.removeprefix('/publ/work')}" for path in paths))
    # 信交出去之后那次检查才断的话，它没来得及记下报了哪几篇，从投递账本里补上
    conn.execute(
        "UPDATE runs SET (finished_at, new_paths, new_count, email_status) ="
        " (SELECT created_at, paths, json_array_length(paths), detail FROM deliveries"
        "  WHERE run_id = runs.id ORDER BY id DESC LIMIT 1)"
        f" WHERE new_count = 0 AND id IN ({_MAILED_RUNS} AND json_valid(paths))"
    )
    conn.commit()
    return {
        "runs": max(runs_fixed, 0),
        "papers": papers_settled,
        "external_failed": external_failed,
    }


# ---------------------------------------------------------------- 行 -> 字典
def row_to_dict(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    for key in ("authors", "jel_codes", "keywords", "topics", "relevance_parts"):
        try:
            data[key] = json.loads(data.get(key) or "[]")
        except (json.JSONDecodeError, TypeError):
            data[key] = []
    return data
