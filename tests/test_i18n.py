"""界面语言。

译文目录和代码是分开维护的，最容易出的错是：改了英文原文忘了改目录，那一句就悄悄
退回英文；或者占位符写错，渲染时抛 KeyError。这里直接从源码里抽出每一处 _()，
逐条核对，不靠人记。
"""
from __future__ import annotations

import ast
import re
import string
from pathlib import Path

import jinja2
import pytest
from fastapi.testclient import TestClient
from jinja2.ext import extract_from_ast

from app import i18n, site_defaults
from app.locales import zh

APP = Path(__file__).resolve().parent.parent / "app"
FUNCTIONS = ("_", "_n")


def _from_python() -> list[tuple[str, tuple]]:
    found = []
    for path in sorted(APP.rglob("*.py")):
        if path.name == "i18n.py" or path.parent.name == "locales":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in FUNCTIONS:
                args = [a.value if isinstance(a, ast.Constant) else None for a in node.args]
                found.append((f"{path.name}:{node.lineno}", (node.func.id, *args)))
    return found


def _from_templates() -> list[tuple[str, tuple]]:
    env = jinja2.Environment()
    found = []
    for path in sorted((APP / "templates").glob("*.html")):
        tree = env.parse(path.read_text(encoding="utf-8"))
        for line, function, message in extract_from_ast(tree, FUNCTIONS, babel_style=False):
            found.append((f"{path.name}:{line}", (function, *message)))
    return found


CALLS = _from_python() + _from_templates()


def _keys(call: tuple) -> list[str]:
    function, first, *rest = call
    if function == "_n":
        return [first, rest[0]]
    return [f"{first}|{rest[0]}" if rest else first]


def test_calls_were_found() -> None:
    """抽取本身失灵的话，下面的检查会全部空过。"""
    assert len(CALLS) > 250
    names = {where.split(":")[0] for where, _call in CALLS}
    assert {"index.html", "paper.html", "admin.html", "main.py", "render.py", "pipeline.py", "bis.py"} <= names


def test_every_call_uses_a_literal() -> None:
    """_() 里必须是写死的字符串，拼出来的串没法翻译。"""
    broken = [where for where, call in CALLS if call[1] is None or (call[0] == "_n" and call[2] is None)]
    # scoring 的 tier_label 之类都写成字面量；真要传变量就改成字典查表
    assert not broken, broken


def test_underscore_is_never_reassigned() -> None:
    """`_` 是翻译函数。函数里只要有一处拿它当丢弃变量，同一函数里的 _() 就会抛 UnboundLocalError。"""
    clashes = []
    for path in sorted(APP.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Name) and node.id == "_" and isinstance(node.ctx, ast.Store)) or (
                isinstance(node, ast.arg) and node.arg == "_"
            ):
                clashes.append(f"{path.name}:{node.lineno}")
    assert not clashes, clashes


def test_every_string_has_a_chinese_entry() -> None:
    missing = sorted({key for _where, call in CALLS for key in _keys(call) if key not in zh.CATALOG})
    assert not missing, "\n".join(missing)


def test_no_stale_chinese_entries() -> None:
    used = {key for _where, call in CALLS for key in _keys(call)}
    stale = sorted(set(zh.CATALOG) - used)
    assert not stale, "\n".join(stale)


def _placeholders(text: str) -> tuple[list[str], list[str]]:
    named = [name for _text, name, _spec, _conv in string.Formatter().parse(text) if name is not None]
    percent = re.findall(r"%(?:\.\d+)?0?\d*[a-zA-Z]", text)
    return sorted(named), percent


@pytest.mark.parametrize("source, target", sorted(zh.CATALOG.items()), ids=lambda value: value[:40])
def test_placeholders_match(source: str, target: str) -> None:
    """%s 类占位符按位置填，顺序也必须一致。"""
    assert _placeholders(source.split("|")[0]) == _placeholders(target)
    assert target.strip()


def test_chinese_text_does_not_use_em_dashes_or_mixed_brackets() -> None:
    for source, target in zh.CATALOG.items():
        assert not set("—「」") & set(target), source          # 引号统一用“”，不用破折号


def test_unknown_language_falls_back_to_the_default() -> None:
    assert i18n._choose("fr") == site_defaults.UI_LANG
    assert i18n._choose("zh-CN") == "zh" and i18n._choose("zh_TW") == "zh" and i18n._choose("EN") == "en"


def test_context_selects_its_own_translation(monkeypatch) -> None:
    monkeypatch.setattr(i18n, "LANG", "zh")
    assert i18n._("Citation") == "引用格式"
    assert i18n._("Citation", "copied") == "括注"
    assert i18n._("Citation", "nowhere") == "引用格式"        # 没有专门译文就用通用的
    assert i18n._("not in the catalog") == "not in the catalog"


def test_plural_forms(monkeypatch) -> None:
    assert i18n._n("{count} page", "{count} pages", 1) == "1 page"
    assert i18n._n("{count} page", "{count} pages", 0) == "0 pages"
    monkeypatch.setattr(i18n, "LANG", "zh")
    assert i18n._n("{count} page", "{count} pages", 1) == "1 页"


def test_site_overrides_win(monkeypatch) -> None:
    monkeypatch.setattr(site_defaults, "TRANSLATIONS", {"Papers": "文库"})
    monkeypatch.setattr(i18n, "_catalogs", {"en": {}})
    monkeypatch.setattr(i18n, "LANG", "zh")
    assert i18n._("Papers") == "文库"
    assert i18n._("Search") == "搜索"


@pytest.fixture
def zh_client(tmp_path, monkeypatch):
    from app import config, db, summaries
    from app.bis import PaperDetail, PaperStub

    monkeypatch.setattr(i18n, "LANG", "zh")
    monkeypatch.setattr(config, "SITE_TITLE", "工作论文监控")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "EXPORT_DIR", tmp_path / "archive")
    monkeypatch.setattr(config, "STRICT_DATA_DIR", False)
    monkeypatch.setattr(config, "RUN_ON_STARTUP", False)
    monkeypatch.setattr(config, "ADMIN_TOKEN", "test-token")
    conn = db.connect(tmp_path / "t.db")
    db.init(conn)
    summaries.init(conn)
    db.insert_stub(conn, PaperStub("/publ/work1400", "1400", "A paper", ["A B"], "2026-12-01"), baseline=False)
    db.update_detail(
        conn, "/publ/work1400",
        PaperDetail(focus="F.", findings="N.", contribution="C.", abstract="A.", jel_codes=["E52 - Policy"], pdf_pages=30),
        relevance=50, relevance_why="x",
    )
    conn.commit()
    conn.close()
    from app.main import app

    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize("path", ["/", "/thesis", "/paper/1400", "/runs", "/admin", "/paper/9999", "/?q=zzz"])
def test_chinese_pages_have_no_english_leftovers(zh_client, path: str) -> None:
    """中文界面里不该剩下英文句子。论文标题、专有名词和代码除外。"""
    body = zh_client.get(path).text
    assert '<html lang="zh-CN">' in body
    content = (r'<p class="clamp takeaway"[^>]*>.*?</p>|<p class="sum-meta">.*?</p>|<div class="sum-title">.*?</div>'
               r"|<script.*?</script>|<style.*?</style>|<code>.*?</code>")
    text = re.sub(content, " ", body, flags=re.S)
    attributes = " ".join(re.findall(r'(?:title|placeholder|aria-label|data-label|data-confirm)="([^"]*)"', text))
    visible = re.sub(r"<[^>]+>", " ", text) + " " + attributes
    leftovers = {
        word for word in re.findall(r"\b[A-Za-z]{4,}\b", visible)
        if word not in {"Working", "Papers", "Markdown", "GitHub", "Actions", "Railway", "SMTP", "workflow", "wpapers",
                        "monitor", "paper", "Admin", "Token", "token", "MAIL", "ADMIN_TOKEN", "sessionStorage", "POST",
                        "SMTP_USER", "SMTP_PASSWORD", "MAIL_TO", "Shanghai", "Asia", "BibTeX", "Policy", "Focus",
                        "Findings", "Contribution", "Abstract"}
    }
    assert not leftovers, f"{path}: {leftovers}"
