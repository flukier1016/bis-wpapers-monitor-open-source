"""订阅源、三种格式的简报、本地生成简报的命令行工具。"""
from __future__ import annotations

import email
import email.policy
import re
import socket
import sqlite3
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from app import config, db, feed, mailer, render
from app.bis import PaperDetail, PaperStub

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import digest as digest_tool  # noqa: E402

from test_pages import client  # noqa: E402,F401
from test_render import PAPER  # noqa: E402

ATOM = {"a": "http://www.w3.org/2005/Atom"}


@pytest.fixture
def site(client, monkeypatch):  # noqa: F811
    """1366 是新论文；1300 是基线里的；1290 发布得早，却是最后才在 BIS 上出现的。"""
    monkeypatch.setattr(config, "PUBLIC_URL", "https://papers.example.org")
    with db.session() as store:
        for series, title, date, baseline, seen in (
            ("1300", "An <old> paper & its\x0b data", "2025-01-15", True, "2026-12-01T08:00:00+00:00"),
            ("1290", "Added late", "2024-06-01", False, "2026-12-21T08:00:00+00:00"),
        ):
            db.insert_stub(store, PaperStub(f"/publ/work{series}", series, title, [], date), baseline=baseline)
            store.execute("UPDATE papers SET first_seen_at = ? WHERE series = ?", (seen, series))
        store.execute("UPDATE papers SET first_seen_at = '2026-07-13T08:00:00+00:00', relevance = 50 WHERE series = '1366'")
        store.execute("UPDATE papers SET detail_at = first_seen_at WHERE detail_fetched = 1")
    return client


def _entries(answer) -> list[ET.Element]:
    return ET.fromstring(answer.content).findall("a:entry", ATOM)


def _text(element: ET.Element, tag: str) -> str:
    return element.findtext(f"a:{tag}", namespaces=ATOM)


# ---------------------------------------------------------------- 订阅源
def test_the_feed_lists_new_arrivals_first(site) -> None:
    answer = site.get("/feed.atom")
    assert answer.headers["content-type"].startswith("application/atom+xml")
    late, new, old = _entries(answer)
    assert [_text(entry, "id") for entry in (late, new, old)] == [
        f"https://www.bis.org/publ/work{series}.htm" for series in ("1290", "1366", "1300")]
    assert (_text(late, "published"), _text(late, "updated")) == ("2024-06-01T00:00:00Z", "2026-12-21T08:00:00Z")
    assert _text(old, "updated") == "2025-01-15T00:00:00Z", "基线论文不能全部显示成部署那天"
    assert _text(old, "title") == "An <old> paper & its data", "XML 不允许的控制字符要去掉"
    assert [name.text for name in new.findall("a:author/a:name", ATOM)] == ["F. Gamboa", "C. Sanchez-Quinto"]
    content = new.find("a:content", ATOM)
    assert content.get("type") == "html" and "<p>Findings text.</p>" in content.text
    assert content.text.count("Findings text.") == 1
    links = {link.get("rel"): link.get("href") for link in new.findall("a:link", ATOM)}
    assert links["related"] == "https://papers.example.org/paper/1366"
    assert links["alternate"].startswith("https://www.bis.org/") and links["enclosure"] == "https://www.bis.org/publ/work1366.pdf"

    whole = ET.fromstring(answer.content)
    assert _text(whole, "updated") == "2026-12-21T08:00:00Z"
    assert whole.find("a:link[@rel='self']", ATOM).get("href") == "https://papers.example.org/feed.atom" == _text(whole, "id")


def test_the_title_of_a_feed_names_its_filters(site, lang) -> None:
    """阅读器里并排放着几个订阅时，只有标题能分清哪个是哪个。"""
    def title(query: str) -> str:
        return _text(ET.fromstring(site.get(f"/feed.atom{query}").content), "title")

    assert title("") == config.SITE_TITLE
    assert title("?jel=E5&year=2026&tier=high") == f"{config.SITE_TITLE} · " + lang("JEL E5 · 2026 · High priority", "JEL E5 · 2026 · 高优先级")
    assert "JEL" not in title("?q=dollar&view=scored")


def test_an_abstract_that_comes_later_updates_the_entry(site) -> None:
    """阅读器靠 updated 判断要不要重新读。检查刚开始时读到的条目还没有摘要。"""
    def updated(series: str) -> str:
        return next(_text(e, "updated") for e in _entries(site.get("/feed.atom")) if _text(e, "id").endswith(f"work{series}.htm"))

    with db.session() as conn:
        conn.execute("UPDATE papers SET detail_fetched = 0, detail_at = '', first_seen_at = '2026-12-20T08:00:00+00:00'")
        conn.execute("UPDATE papers SET is_baseline = (series != '1366')")
    assert (updated("1366"), updated("1300")) == ("2026-12-20T08:00:00Z", "2025-01-15T00:00:00Z")
    with db.session() as conn:
        for series in ("1366", "1300"):
            db.update_detail(conn, f"/publ/work{series}", PaperDetail(abstract="Now it is here."))
        first = conn.execute("SELECT detail_at FROM papers WHERE series = '1366'").fetchone()[0]
        conn.execute("UPDATE papers SET detail_at = '2026-12-21T09:00:00+00:00'")
        db.update_detail(conn, "/publ/work1366", PaperDetail(abstract="Read once more."))
    assert first[:4] >= "2026"
    assert updated("1366") == updated("1300") == "2026-12-21T09:00:00Z", "再读一遍不算新消息"
    with db.session() as conn:
        conn.execute("UPDATE papers SET detail_at = '2026-12-20T08:05:00+00:00'")
    assert updated("1300") == "2025-01-15T00:00:00Z", "建基线时顺带补上的摘要不算新消息"
    with db.session() as conn:
        conn.execute("UPDATE papers SET first_seen_at = '2026-12-20T23:58:00+00:00', detail_at = '2026-12-21T00:03:00+00:00'")
    assert (updated("1366"), updated("1300")) == ("2026-12-21T00:03:00Z", "2025-01-15T00:00:00Z"), "半夜建的基线，前后也是同一次检查"


def test_papers_without_a_score_are_not_called_unimportant(site, lang) -> None:
    with db.session() as conn:
        conn.execute("UPDATE papers SET detail_fetched = 0, relevance = 0, relevance_why = '' WHERE series = '1300'")
        papers = [db.row_to_dict(db.get_paper(conn, f"/publ/work{series}")) for series in ("1300", "1366")]
    entry = next(e for e in _entries(site.get("/feed.atom")) if _text(e, "id").endswith("work1300.htm"))
    low = lang("Low (0)", "低（0）")
    assert low not in _text(entry, "content") and lang("System score", "系统评分") not in _text(entry, "content")
    for draw in (render.to_text, render.to_markdown, render.to_html):
        text = draw(papers)
        assert low not in text and lang("Low 0", "低 0") not in text and lang("Pending", "待抓取") in text


def test_every_entry_has_what_the_standard_requires(site) -> None:
    whole = ET.fromstring(site.get("/feed.atom").content)
    for element in (whole, *whole.findall("a:entry", ATOM)):
        assert all(_text(element, tag) for tag in ("id", "title", "updated"))
        assert len(element.findall("a:link[@rel='alternate']", ATOM)) == 1
    assert whole.find("a:author/a:name", ATOM).text, "没有作者的论文靠整个源的作者兜底"


def test_the_feed_takes_the_filters_of_the_home_page(site, lang) -> None:
    def found(**params) -> list[str]:
        return [_text(entry, "title") for entry in _entries(site.get("/feed.atom", params=params))]

    assert found(jel="G2") == found(tier="high") == found(q="provisioning") == ["Assessing the effects of recent provisioning rules"]
    assert found(limit=1) == found(limit=1, sort="relevance") == ["Added late"], "始终新的在前"
    whole = ET.fromstring(site.get("/feed.atom", params={"tier": "high", "jel": "G2", "sort": "relevance", "limit": 5}).content)
    assert _text(whole, "title").endswith(lang(" · JEL G2 · High priority", " · JEL G2 · 高优先级"))
    assert whole.find("a:link[@rel='self']", ATOM).get("href") == "https://papers.example.org/feed.atom?jel=G2&tier=high&limit=5"
    assert whole.find("a:link[@rel='alternate']", ATOM).get("href") == "https://papers.example.org/?jel=G2&tier=high"
    for bad in ({"limit": 0}, {"limit": 101}, {"tier": "x"}):
        answer = site.get("/feed.atom", params=bad)
        assert answer.status_code == 422 and answer.headers["content-type"] == "application/json"


def test_an_unchanged_feed_is_not_sent_again(site) -> None:
    tag = site.get("/feed.atom").headers["etag"]
    for seen in (tag, f"W/{tag}", f'"other", {tag}', "*"):
        answer = site.get("/feed.atom", headers={"If-None-Match": seen})
        assert (answer.status_code, answer.content, answer.headers["etag"]) == (304, b"", tag)
    assert site.get("/feed.atom", headers={"If-None-Match": '"other"'}).status_code == 200
    with db.session() as store:
        store.execute("UPDATE papers SET abstract = 'Now complete.' WHERE series = '1366'")
    assert site.get("/feed.atom", headers={"If-None-Match": tag}).status_code == 200
    assert site.head("/feed.atom").status_code == 200


def test_the_feed_works_without_papers_or_a_public_address(site, monkeypatch) -> None:
    monkeypatch.setattr(config, "PUBLIC_URL", "")
    whole = ET.fromstring(site.get("/feed.atom", params={"q": "zzz"}).content)
    assert _text(whole, "id") == "http://testserver/feed.atom?q=zzz" and _text(whole, "updated")
    assert whole.findall("a:entry", ATOM) == []


def test_dates_that_are_missing_or_odd(site) -> None:
    paper = {**PAPER, "path": "/publ/work1", "first_seen_at": "2026-12-01T08:00:00", "is_baseline": 1}
    for date in ("", "1997", None):
        whole = ET.fromstring(feed.build([{**paper, "pub_date": date}], base="https://x.org", link="/f", page="/"))
        entry = whole.find("a:entry", ATOM)
        assert _text(entry, "published") is None and _text(entry, "updated") == "2026-12-01T08:00:00Z"


def test_pages_point_to_the_feed(site, lang) -> None:
    assert 'type="application/atom+xml"' in site.get("/runs").text
    body = site.get("/", params={"jel": "G2", "sort": "relevance"}).text
    assert body.count('href="/feed.atom?jel=G2"') == 2, "页头给阅读器自动发现，正文给人点"
    assert lang("Subscribe to these results", "订阅这个结果") in body


# ---------------------------------------------------------------- 简报的三种格式
@pytest.fixture
def with_digest(site):
    with db.session() as store:
        run = db.start_run(store, "schedule")
        db.finish_run(store, run, status="ok", new_count=2, new_paths=["/publ/work1290", "/publ/work1366"])
        store.execute("UPDATE runs SET finished_at = '2026-12-21T08:00:00+00:00'")
    return site


@pytest.mark.parametrize("kind, media, marker", [
    ("md", "text/plain", "## 1. Assessing the effects"), ("html", "text/html", "<h2>1. Assessing the effects"),
    ("txt", "text/plain", "\n1. Assessing the effects"),
])
def test_the_latest_digest_in_three_formats(with_digest, monkeypatch, kind, media, marker) -> None:
    monkeypatch.setattr(config, "TIMEZONE", "Asia/Shanghai")
    answer = with_digest.get(f"/digest/latest.{kind}")
    assert answer.headers["content-type"].startswith(media)
    assert marker in answer.text and "Added late" in answer.text
    assert "2026-12-21 16:00 (Asia/Shanghai)" in answer.text, "写那次检查的时间，不是打开网页的时间"
    assert f'href="/digest/latest.{kind}"' in with_digest.get("/runs").text


def test_digest_formats_that_do_not_exist(site, lang) -> None:
    for kind in ("md", "html", "txt"):
        assert lang("No digest yet", "还没有简报") in site.get(f"/digest/latest.{kind}").text
    answer = site.get("/digest/latest.docx")
    assert answer.status_code == 404 and "md, html, txt" in answer.text
    assert "application/json" in site.get("/digest/other.txt").headers["content-type"]


def test_plain_text_has_no_markup_and_short_lines(lang) -> None:
    abstract = "Banks & <non-banks> fund themselves in *dollars*. " * 12
    link = "https://www.bis.org/publications/" + "a-very-long-address-" * 6
    first = {**PAPER, "abstract": abstract, "pdf_url": link}
    text = render.to_text([first, {**PAPER, "series": "1368", "findings": "", "focus": "", "contribution": "", "abstract": "", "teaser": ""}])
    assert abstract.strip() in " ".join(text.split()), "原文不改写、不转义"
    assert link in text, "网址不能折断"
    assert all(render._columns(line) <= 76 for line in text.splitlines() if link not in line)
    assert not any(line.startswith(("，", "。", "；", "：", "、", "）", " ，")) for line in text.splitlines())
    assert "**" not in text and "](" not in text and "<b>" not in text
    assert text.count("Findings paragraph.") == 1
    assert lang("No abstract is available yet", "暂时没有摘要") in text
    assert lang("not the authors", "非作者观点") in text


def test_an_address_is_followed_by_a_blank(lang) -> None:
    """中文的全角括号紧贴网址时，邮件客户端会把括号也当成网址的一部分。"""
    text = render.to_text([{**PAPER, "pdf_url": "https://www.bis.org/publ/work1404.pdf", "pdf_pages": 89, "pdf_size_kb": 1}])
    assert "https://www.bis.org/publ/work1404.pdf" + lang(" (89 pages, 1 KB)", " （89 页、1 KB）") in text
    assert not re.search(r"https?://\S*（", text)


def test_the_web_digest_is_readable_on_a_phone() -> None:
    page = render.to_html([PAPER, PAPER])
    assert "<meta name='viewport' content='width=device-width,initial-scale=1'>" in page
    title = re.search("<title>(.+?)</title>", page).group(1)
    assert f"<h1>{title}</h1>" in page


def test_wrapping_chinese_text() -> None:
    text = "排序为系统自动计算，" * 12
    lines = render._wrap(text).splitlines()
    assert "".join(lines) == text and len(lines) == 4
    assert all(render._columns(line) <= 76 for line in lines)
    assert render._wrap("字" * 38 + "，" + "后") == "字" * 37 + "\n字，后", "句读不能落到行首"
    assert render._wrap("one two", "  ") == "one two" and render._wrap("") == ""
    assert render._wrap("a\n\nb") == "a\n\nb", "分段保留"


def test_the_email_contains_plain_text_and_html(monkeypatch) -> None:
    monkeypatch.setattr(config, "MAIL_TO", ["reader@example.org"])
    monkeypatch.setattr(config, "MAIL_FROM", "monitor@example.org")
    message = mailer.build_digest([PAPER], checked="that day")
    plain, page = message.iter_parts()
    assert (plain.get_content_type(), page.get_content_type()) == ("text/plain", "text/html")
    assert plain.get_content() == render.to_text([PAPER], checked="that day")
    assert "that day" in page.get_content()


@pytest.mark.parametrize("sender, expected", [
    ("monitor@example.org", ("Papers", "monitor@example.org")),
    ("BIS Digest <monitor@example.org>", ("BIS Digest", "monitor@example.org")),
    ('"Digest, weekly" <monitor@example.org>', ("Digest, weekly", "monitor@example.org")),
])
def test_the_sender_may_have_a_name(monkeypatch, sender, expected) -> None:
    monkeypatch.setattr(config, "SITE_TITLE", "Papers")
    monkeypatch.setattr(config, "MAIL_FROM", sender)
    monkeypatch.setattr(config, "MAIL_TO", ["reader@example.org"])
    message = email.message_from_bytes(mailer.build_digest([PAPER]).as_bytes(), policy=email.policy.default)
    (address,) = message["From"].addresses
    assert (address.display_name, address.addr_spec) == expected


def test_the_relay_gets_the_text_version(site) -> None:
    preview = site.post("/admin/preview-digest", headers={"X-Admin-Token": "test-token"}).json()
    assert "[Preview]" in preview["text"] or "预览" in preview["text"]
    assert "**" not in preview["text"]


# ---------------------------------------------------------------- 命令行
@pytest.fixture
def offline(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("no connection expected")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(mailer, "_connect", refuse)


def _state() -> list[tuple]:
    with db.session() as store:
        return [tuple(row) for table in ("papers", "runs", "deliveries") for row in store.execute(f"SELECT * FROM {table}")]


def test_the_tool_writes_every_format_and_changes_nothing(with_digest, offline, capsys, lang) -> None:
    before = _state()
    for kind, marker in (("txt", "\n1. Assessing"), ("md", "## 1. Assessing"), ("html", "<h2>1. Assessing"), ("eml", "Subject: ")):
        assert digest_tool.main(["--format", kind]) == 0
        written = capsys.readouterr().out
        assert marker in written
    message = email.message_from_string(written, policy=email.policy.default)
    assert lang("2 new papers", "2 篇新论文") in message["Subject"]
    assert [part.get_content_type() for part in message.iter_parts()] == ["text/plain", "text/html"]
    assert _state() == before


def test_the_tool_can_pick_papers(with_digest, capsys) -> None:
    assert digest_tool.main(["--papers", "1300", "1366"]) == 0
    written = capsys.readouterr().out
    assert "No 1300" in written and "No 1366" in written and "Added late" not in written
    assert written.index("No 1366") < written.index("No 1300"), "按优先级排"
    with pytest.raises(SystemExit, match="Not in the database: 9999"):
        digest_tool.main(["--papers", "1366", "9999"])
    assert digest_tool.main(["--waiting"]) == 0
    assert "Added late" in capsys.readouterr().out
    with db.session() as store:
        db.mark_reported(store, [row["path"] for row in db.unreported(store)])
    assert digest_tool.main(["--waiting"]) == 1


def test_the_tool_counts_a_paper_once_and_reports_a_broken_database(with_digest, tmp_path, monkeypatch, capsys) -> None:
    assert digest_tool.main(["--papers", "1366", "1366"]) == 0
    assert capsys.readouterr().out.count("Assessing the effects") == 1
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"SQLite format 3\0" + b"nonsense" * 600)
    monkeypatch.setattr(config, "DB_PATH", broken)
    assert digest_tool.main([]) == 2, "1 的意思是没有论文"
    assert "Cannot read the database" in capsys.readouterr().err


def test_the_tool_without_a_database(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "none.db")
    assert digest_tool.main([]) == 2
    assert "Run a check first" in capsys.readouterr().err and not (tmp_path / "none.db").exists()


def test_the_tools_cannot_write_to_the_database(site) -> None:
    conn = db.connect_read_only(config.DB_PATH)
    assert db.count_papers(conn) == 3
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        conn.execute("DELETE FROM papers")
    conn.close()
