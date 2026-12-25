"""tools/pdftext.py 怎么找到论文的 PDF。全部离线。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import httpx
import pytest

from app import config, db
from app.bis import PaperStub

from test_parser import FIXTURES, _card, _listing

ROOT = Path(__file__).resolve().parent.parent


spec = importlib.util.spec_from_file_location("pdftext", ROOT / "tools" / "pdftext.py")
pdftext = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pdftext)


def _pdftext_site(monkeypatch, routes: dict[str, httpx.Response]) -> list[str]:
    asked: list[str] = []

    def handler(request):
        asked.append(request.url.path)
        return routes.get(request.url.path, httpx.Response(404))

    real = httpx.Client
    monkeypatch.setattr(pdftext.httpx, "Client",
                        lambda **kw: real(transport=httpx.MockTransport(handler), follow_redirects=True))
    monkeypatch.setattr(pdftext.time, "sleep", lambda s: None)
    return asked


def test_pdftext_finds_new_papers_without_an_old_address(monkeypatch, tmp_path) -> None:
    """换站之后的新论文没有 /publ/workNNNN.htm，要到最新列表里找。"""
    page = (FIXTURES / "paper_wp1404.html").read_text(encoding="utf-8")
    listing = _listing(_card("1405", href="/publications/other"), _card(series=None, title="A slip on the BIS side"),
                       _card("1404", href="/publications/term"))
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "none.db")
    asked = _pdftext_site(monkeypatch, {"/publications": httpx.Response(200, text=listing),
                                        "/publications/term": httpx.Response(200, text=page)})
    assert pdftext.find_pdf_url("1404").endswith("working-paper-1404-term-structure-dollar-funding.pdf")
    assert asked == ["/publ/work1404.htm", "/publications", "/publications/term"]
    with pytest.raises(SystemExit, match="no page for this number"):
        pdftext.find_pdf_url("9999")


def test_pdftext_reads_a_file_once_and_never_keeps_a_web_page(monkeypatch, tmp_path) -> None:
    import io

    from pypdf import PdfWriter

    writer, file = PdfWriter(), io.BytesIO()
    for _page in range(2):
        writer.add_blank_page(width=200, height=200)
    writer.write(file)
    answers = iter([b"<html>moved</html>", file.getvalue()])
    monkeypatch.setattr(pdftext, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(pdftext, "find_pdf_url", lambda series: "https://www.bis.org/found.pdf")
    monkeypatch.setattr(pdftext.httpx, "get", lambda url, **kw: httpx.Response(
        200, content=next(answers), request=httpx.Request("GET", url)))
    with pytest.raises(SystemExit, match="not a PDF"):
        pdftext.fetch_text("1404")
    for _again in range(2):
        text = pdftext.fetch_text("1404")
        assert "[PAGE 1]" in text and "[PAGE 2]" in text and "[PAGE 3]" not in text
    writer.add_blank_page(width=200, height=200)
    writer.write(longer := io.BytesIO())
    answers = iter([longer.getvalue()])
    assert "[PAGE 3]" in pdftext.fetch_text("1404", "https://www.bis.org/x.pdf"), "指定了地址就重新下载"
    assert "[PAGE 3]" in pdftext.fetch_text("1404"), "之后的核验都用这一份"


@pytest.mark.parametrize("spec, shown", [("2", [2]), ("2-3", [2, 3]), ("3-", [3, 4]), (" 1-1 ", [1]), ("9", []), ("abc", None), ("-3", None), ("1-x", None)])
def test_pdftext_takes_pages_and_ranges(monkeypatch, capsys, spec, shown) -> None:
    text = "".join(f"\n\n===== [PAGE {page}] =====\n\nText of page {page}." for page in range(1, 5))
    monkeypatch.setattr(pdftext, "fetch_text", lambda series, url="": text)
    monkeypatch.setattr("sys.argv", ["pdftext.py", "1404", f"--pages={spec}"])
    if shown is None:
        with pytest.raises(SystemExit):
            pdftext.main()
        assert "is not a page or a range" in capsys.readouterr().err
    else:
        assert pdftext.main() == 0
        assert [int(line[-2]) for line in capsys.readouterr().out.splitlines() if line.startswith("Text")] == shown


def test_one_wrong_page_does_not_stop_the_other_offsets(monkeypatch, tmp_path, capsys) -> None:
    from tools import page_offset

    text = "".join(f"\n\n===== [PAGE {page}] =====\n\nA line of text.\n{page - 3 if page > 3 else 'cover'}\n" for page in range(1, 21))

    def fetch(series: str) -> str:
        if series == "1300":
            raise SystemExit("work1300: BIS has no page for this number")
        return text

    for series in ("1300", "1404"):
        (tmp_path / f"work{series}.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(page_offset, "SUMMARY_DIR", tmp_path)
    monkeypatch.setattr(page_offset, "fetch_text", fetch)
    monkeypatch.setattr("sys.argv", ["page_offset.py", "--all", "--write"])
    assert page_offset.main() == 0
    out = capsys.readouterr().out
    assert "work1300: 失败 SystemExit: work1300: BIS has no page" in out and "work1404: 偏移 +3" in out
    assert (tmp_path / "work1300.json").read_text(encoding="utf-8") == "{}"
    assert '"pdf_page_offset": 3' in (tmp_path / "work1404.json").read_text(encoding="utf-8")


def test_pdftext_prefers_the_address_the_monitor_already_stored(monkeypatch, tmp_path) -> None:
    page = (FIXTURES / "paper_wp1404.html").read_text(encoding="utf-8")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "bis.db")
    with db.session() as store:
        db.insert_stub(store, PaperStub("/publ/work1404", "1404", "T", source_url="https://www.bis.org/publications/term"),
                       baseline=True)
    asked = _pdftext_site(monkeypatch, {"/publications/term": httpx.Response(200, text=page)})
    assert pdftext.find_pdf_url("1404").endswith(".pdf")
    assert asked == ["/publications/term"]


def test_pdftext_tries_the_old_address_when_the_stored_one_is_gone(monkeypatch, tmp_path) -> None:
    page = (FIXTURES / "paper_wp1404.html").read_text(encoding="utf-8")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "bis.db")
    with db.session() as store:
        db.insert_stub(store, PaperStub("/publ/work1404", "1404", "T", source_url="https://www.bis.org/publications/gone"),
                       baseline=True)
    asked = _pdftext_site(monkeypatch, {"/publ/work1404.htm": httpx.Response(200, text=page)})
    assert pdftext.find_pdf_url("1404").endswith(".pdf")
    assert asked == ["/publications/gone", "/publ/work1404.htm"]
