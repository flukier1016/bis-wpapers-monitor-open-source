"""现网自检工具：离线跑在夹具上，确认页面变了它会报错。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from app import bis

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"

spec = importlib.util.spec_from_file_location("check_live", ROOT / "tools" / "check_live.py")
check_live = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_live)


def _run(monkeypatch, *argv: str) -> int:
    monkeypatch.setattr("sys.argv", ["check_live.py", *argv])
    return check_live.main()


@pytest.mark.parametrize("name", [
    "paper_wp1300.html", "paper_wp1380.html", "paper_wp1381.html", "paper_wp1404.html",
    "listing_page0.html", "listing_2026-12-25.html", "listing_last_page.html",
])
def test_saved_pages_pass(monkeypatch, capsys, name) -> None:
    assert _run(monkeypatch, "--html", str(FIXTURES / name)) == 0
    assert "MISSING" not in capsys.readouterr().out


def test_layout_drift_fails_the_check(monkeypatch, capsys, tmp_path) -> None:
    page = (FIXTURES / "paper_wp1404.html").read_text(encoding="utf-8")
    drifted = tmp_path / "drifted.html"
    assert "<h3>Findings</h3>" in page
    drifted.write_text(page.replace("<h3>Findings</h3>", "<h3>Results</h3>"), encoding="utf-8")
    assert _run(monkeypatch, "--html", str(drifted)) == 1
    assert "findings     MISSING" in capsys.readouterr().out


def test_a_different_paper_fails_the_check(capsys) -> None:
    page = (FIXTURES / "paper_wp1404.html").read_text(encoding="utf-8")
    assert check_live.report_paper(page, "1404")
    assert not check_live.report_paper(page, "1405")
    assert "WRONG PAPER" in capsys.readouterr().out


def test_snapshots_shorten_the_text_but_keep_what_the_parser_reads() -> None:
    page = (FIXTURES / "paper_wp1300.html").read_text(encoding="utf-8").replace("[...]", "and so on " * 60)
    before = bis.parse_publication_detail(page)
    after = bis.parse_publication_detail(check_live.trim(page))
    for name in check_live.SECTIONS:
        assert len(getattr(before, name)) > 600
        assert 0 < len(getattr(after, name)) <= check_live.PARAGRAPH_LIMIT + len(" [...]")
        assert getattr(after, name)[:80] == getattr(before, name)[:80]
    for name in ("series", "jel_codes", "keywords", "pdf_url", "pdf_pages"):
        assert getattr(after, name) == getattr(before, name)
    # 再裁一次不应该再变，夹具可以反复重存
    assert check_live.trim(check_live.trim(page)) == check_live.trim(page)


@pytest.mark.parametrize("old, new, message", [
    ("pager__item--last", "pager__end", "WRONG LAST PAGE"),
    ('class="card-link"', 'class="card-anchor"', "UNREADABLE: A BIS listing entry has no link: "),
    ('class="card-header"', 'class="card-top"', "UNREAD ENTRIES: 10 cards on the page"),
    ("card-author__link", "card-person", "MISSING authors"),
    ("card-date", "card-day", "MISSING pub_date"),
])
def test_a_renamed_class_on_the_listing_fails_the_check(monkeypatch, capsys, tmp_path, old, new, message) -> None:
    page = (FIXTURES / "listing_2026-12-25.html").read_text(encoding="utf-8")
    assert old in page
    drifted = tmp_path / "drifted.html"
    drifted.write_text(page.replace(old, new, 1) if message.startswith("UNREAD") else page.replace(old, new), encoding="utf-8")
    assert _run(monkeypatch, "--html", str(drifted)) == 1
    assert message in capsys.readouterr().out


def test_paper_pages_with_cards_are_still_papers(monkeypatch, capsys, tmp_path) -> None:
    """30 篇现网论文页里有 6 篇带数据集或附录卡片。"""
    page = (FIXTURES / "paper_wp1404.html").read_text(encoding="utf-8")
    saved = tmp_path / "with_card.html"
    saved.write_text(page.replace("</body>", '<div class="card-wrapper"><p>Data set</p></div></body>'), encoding="utf-8")
    assert _run(monkeypatch, "--html", str(saved)) == 0
    assert "abstract     ok" in capsys.readouterr().out
