"""中文深度总结层。

与自动抓取的四段式摘要不同，这里的内容是**通读 PDF 全文之后写的**，
覆盖抓取拿不到的那三个维度（关键证据、局限性、实际意义）。

存储方式刻意选了「仓库里的 JSON 文件 + 启动时载入数据库」：
  * 放仓库 -> 可版本管理、可 diff、可复查，卷丢了也不会丢总结
  * 载入库 -> 仪表盘搜索能覆盖到中文正文

写作规范（见 summaries/README.md）：
  * key_evidence 里的每个数字都必须能在 PDF 原文里逐字找到，
    并标注它出自哪张表/哪张图 —— 毕业论文引用错系数比没有系数糟糕得多。
  * 作者结论与二次分析分开标注，不把"我的推断"写成"作者发现"。
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from pathlib import Path
from typing import Any, Callable

from . import db, identity
from .i18n import _

log = logging.getLogger(__name__)

SUMMARY_DIR = Path(__file__).resolve().parent.parent / "summaries"

SCHEMA = """
CREATE TABLE IF NOT EXISTS summaries (
    series            TEXT PRIMARY KEY,
    title_zh          TEXT NOT NULL DEFAULT '',
    citation          TEXT NOT NULL DEFAULT '',
    theme             TEXT NOT NULL DEFAULT '',
    research_question TEXT NOT NULL DEFAULT '',
    core_findings     TEXT NOT NULL DEFAULT '[]',
    method_and_data   TEXT NOT NULL DEFAULT '',
    key_evidence      TEXT NOT NULL DEFAULT '[]',
    contribution      TEXT NOT NULL DEFAULT '',
    limitations       TEXT NOT NULL DEFAULT '',
    implications      TEXT NOT NULL DEFAULT '',
    key_takeaway      TEXT NOT NULL DEFAULT '',
    thesis            TEXT NOT NULL DEFAULT '{}',
    review            TEXT NOT NULL DEFAULT '{}',
    review_status     TEXT NOT NULL DEFAULT 'pending',
    generated_by      TEXT NOT NULL DEFAULT '',
    generated_at      TEXT NOT NULL DEFAULT '',
    source_chars      INTEGER NOT NULL DEFAULT 0,
    -- 印刷页码 -> PDF 页码的偏移，及该偏移适用到第几页（附录常重新编号）
    pdf_page_offset      INTEGER NOT NULL DEFAULT 0,
    pdf_page_valid_until INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_summaries_theme ON summaries(theme);
"""

# 质检状态。刻意让「未通过」在页面上显眼——首轮 13 篇全部没通过质检，
# 问题不是编造数字（一个都没有），而是把作者的单变量结论说成多变量结论、
# 跨 horizon 混用系数、比较关系写反这类归属错误。这些正是答辩时会被当场
# 问倒的东西，所以宁可显示警告，也不能让人以为通过了核验。
REVIEW_STATES = ("passed", "issues", "pending")


def review_label(status: str) -> tuple[str, str]:
    """质检状态的 (短标签, 一句说明)。"""
    return {
        "passed": (_("Reviewed"), _("Reviewed against the original PDF; verify before citing")),
        "issues": (_("Review issues"), _("Unresolved issues; check the original before citing")),
        "pending": (_("Pending review"), _("Not independently reviewed; check the original before citing")),
    }[status if status in REVIEW_STATES else "pending"]

# 落库时需要序列化成 JSON 的字段
_JSON_FIELDS = ("core_findings", "key_evidence", "thesis", "review")
_TEXT_FIELDS = (
    "title_zh", "citation", "research_question", "method_and_data",
    "contribution", "limitations", "implications", "key_takeaway",
    "generated_by", "generated_at",
)


def sections() -> list[tuple[str, str]]:
    """渲染顺序：中文标题 -> 七个维度。"""
    return [
        ("research_question", _("Research question")),
        ("core_findings", _("Core findings")),
        ("method_and_data", _("Method and data")),
        ("key_evidence", _("Key evidence")),
        ("contribution", _("Contribution")),
        ("limitations", _("Limitations")),
        ("implications", _("Implications")),
    ]


# 建表之后新增的字段。老库里没有这些列，靠 ensure_columns 补上 ——
# 否则加一个字段就会让已部署的实例在启动时崩掉。
ADDED_COLUMNS = {
    "review": "TEXT NOT NULL DEFAULT '{}'",
    "review_status": "TEXT NOT NULL DEFAULT 'pending'",
    "pdf_page_offset": "INTEGER NOT NULL DEFAULT 0",
    "pdf_page_valid_until": "INTEGER NOT NULL DEFAULT 0",
}


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    db.ensure_columns(conn, "summaries", ADDED_COLUMNS)
    conn.commit()


# 笔记是手写的 JSON，最容易错的是形状。页面照着固定的形状渲染：该是列表的写成一段文字，会被拆成
# 一个字一条；该是文字的写成数字，整页打不开。所以在载入时就核对，并说出是哪个字段
_LIST_FIELDS = {"related_series", "research_gaps", "caveats"}


def _single(value: Any, name: str) -> Any:
    if isinstance(value, (dict, list)):
        raise ValueError(_("{name} must be text").format(name=name))
    return value


def _text(value: Any, name: str) -> str:
    return "" if _single(value, name) is None else str(value)


def _number(value: Any, name: str) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        raise ValueError(_("{name} must be a whole number").format(name=name)) from None


def _items(value: Any, name: str, read: Callable[[Any, str], Any] = _text) -> list[Any]:
    if not isinstance(value or [], list):
        raise ValueError(_("{name} must be a list").format(name=name))
    return [read(item, f"{name}[{index}]") for index, item in enumerate(value or [])]


def _object(value: Any, name: str, read: Callable[[Any, str], Any] = _text) -> dict[str, Any]:
    if not isinstance(value or {}, dict):
        raise ValueError(_("{name} must be an object").format(name=name))
    return {key: (_items if key in _LIST_FIELDS else read)(item, f"{name}.{key}") for key, item in (value or {}).items()}


def _columns(data: Any) -> dict[str, Any]:
    """一份笔记 -> summaries 表的一行。形状不对就报错。"""
    if not isinstance(data, dict):
        raise ValueError(_("{name} must be an object").format(name=_("The note")))
    series = _text(data.get("series"), "series").strip()
    if not (series.isascii() and series.isdigit()):
        raise ValueError(_("series must be the number of the paper"))

    values: dict[str, Any] = {"series": series}
    for field in _TEXT_FIELDS:
        values[field] = _text(data.get(field), field)
    parts: dict[str, Any] = {
        "core_findings": _items(data.get("core_findings"), "core_findings"),
        "key_evidence": _items(data.get("key_evidence"), "key_evidence", _object),
        "thesis": _object(data.get("thesis"), "thesis"),
        "review": _object(data.get("review"), "review", _single),
    }
    for field, value in parts.items():
        values[field] = json.dumps(value, ensure_ascii=False)
    values["theme"] = parts["thesis"].get("theme", "")
    for field in ("source_chars", "pdf_page_offset", "pdf_page_valid_until"):
        values[field] = _number(data.get(field), field)

    status = parts["review"].get("status")
    values["review_status"] = status if status in REVIEW_STATES else "pending"
    return values


def upsert(conn: sqlite3.Connection, data: dict[str, Any]) -> None:
    _write(conn, _columns(data))


def _write(conn: sqlite3.Connection, values: dict[str, Any]) -> None:
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _value in values)
    updates = ", ".join(f"{c}=excluded.{c}" for c in values if c != "series")
    conn.execute(
        f"INSERT INTO summaries ({columns}) VALUES ({placeholders})"
        f" ON CONFLICT(series) DO UPDATE SET {updates}",
        list(values.values()),
    )


def load_from_disk(conn: sqlite3.Connection, directory: Path | None = None) -> int:
    """让数据库里的笔记和 summaries/*.json 一致。启动时调用，幂等。

    文件是唯一的来源：删掉文件，笔记也跟着消失。写坏的只跳过那一份，
    之前载入过的版本留着，不能让一份笔记拦住整个服务启动。
    """
    loaded, found = 0, set()
    for path in sorted(Path(directory or SUMMARY_DIR).glob("work*.json")):
        name = path.stem.removeprefix("work")
        found.add(name)
        try:
            values = _columns(json.loads(path.read_text(encoding="utf-8")))
            if values["series"] != name:        # 复制一份当模板、忘了改刊号，会盖掉原来那篇的笔记
                raise ValueError(_("its series field says {series}").format(series=values["series"]))
            _write(conn, values)
            loaded += 1
        except Exception as exc:
            log.error(_("Could not load the Chinese note %s: %s"), path.name, exc)
    for series in series_with_summary(conn) - found:
        conn.execute("DELETE FROM summaries WHERE series = ?", (series,))
    conn.commit()
    if loaded:
        log.info(_("Loaded %d Chinese research notes"), loaded)
    return loaded


def get(conn: sqlite3.Connection, series: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM summaries WHERE series = ?", (str(series),)
    ).fetchone()
    return _row_to_dict(row) if row else None


_CITED_TITLE = re.compile(r"\(\d{4}[^)]*\)\.?\s*(.+?)[.?!]*\s*BIS Working Paper")


def other_paper(zh: dict[str, Any], paper: dict[str, Any]) -> str:
    """笔记写的要是另一篇论文，返回那一篇的标题，否则是空串。

    笔记按刊号对应论文，而 BIS 会更正刊号，那时笔记就到了别的论文名下。拿引用里的标题来认；
    引用里读不出标题的，不下结论。
    """
    match = _CITED_TITLE.search(zh.get("citation") or "")
    cited, title = match.group(1) if match else "", paper["title"]
    shorter, longer = sorted((cited.casefold(), title.casefold()), key=len)
    # 副标题有时一处写了、另一处没写
    same = identity.alike(cited, title) or len(shorter) >= 20 and longer.startswith(shorter)
    return "" if same else cited


def list_all(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM summaries ORDER BY CAST(series AS INTEGER) DESC"
    )
    return [_row_to_dict(r) for r in rows]


def neighbours(
    conn: sqlite3.Connection, series: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """当前总结在「同主题优先、再按刊号」顺序下的上一篇与下一篇。

    写文献综述时是按主题成组读的，所以同主题的排在一起翻更顺手；
    读完一个主题会自然滑到下一个主题，不至于走到死胡同。
    """
    items = list_all(conn)
    if not items:
        return None, None
    items.sort(key=lambda x: (x.get("theme") or "", -int(x["series"])))
    index = next(
        (i for i, x in enumerate(items) if str(x["series"]) == str(series)), None
    )
    if index is None:
        return None, None
    prev_item = items[index - 1] if index > 0 else None
    next_item = items[index + 1] if index + 1 < len(items) else None
    return prev_item, next_item


def series_with_summary(conn: sqlite3.Connection) -> set[str]:
    return {r["series"] for r in conn.execute("SELECT series FROM summaries")}


def count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) AS n FROM summaries").fetchone()["n"])


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    for field in _JSON_FIELDS:
        default: Any = {} if field in ("thesis", "review") else []
        try:
            data[field] = json.loads(data.get(field) or "null")
        except (json.JSONDecodeError, TypeError):
            data[field] = default
        if data[field] is None:
            data[field] = default

    status = data.get("review_status") or "pending"
    data["review_label"], data["review_note"] = review_label(status)
    data["review_ok"] = status == "passed"
    return data


def review_counts(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT review_status, COUNT(*) AS n FROM summaries GROUP BY review_status"
    )
    counts = {status: 0 for status in REVIEW_STATES}
    for row in rows:
        counts[row["review_status"]] = row["n"]
    return counts
