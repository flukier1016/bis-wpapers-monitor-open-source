"""排序规则：读文件、匹配、打分的组成、重算。"""
from __future__ import annotations

import importlib.util
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import bis, config, db, i18n, pipeline, ranking, scoring
from app.bis import PaperDetail, PaperStub

from test_pages import client  # noqa: F401
from test_pipeline import FakeClient, make_stub, use_client

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
BUILT_IN = ranking.BUILT_IN.read_text(encoding="utf-8")


def _rules(text: str) -> ranking.Rules:
    import tomllib

    return ranking.parse(text, tomllib.loads(BUILT_IN))


def _score(title: str = "", rules: str = "", **fields) -> scoring.Score:
    return scoring.score_paper(title, PaperDetail(**fields), rules=_rules(rules))


def _points(score: scoring.Score, kind: str) -> dict[str, int]:
    return {part.name: part.points for part in score.parts if part.kind == kind}


# ---------------------------------------------------------------- 匹配
@pytest.mark.parametrize("term, text, found", [
    ("repo", "Repos and reverse repo rates", True), ("repo", "as reported in this report", False),
    ("spread", "credit spreads", True), ("spread", "a widespread view", False), ("swap", "FX swaps", True),
    ("exchange rate", "Exchange-rate pass-through", True), ("exchange rate", "exchange\u00a0rates", True),
    ("exchange rate", "the exchange of rates", False), ("exchange rate", "exchange | rate", False),
    ("currency", "currencies", True), ("currency", "cross-currency basis", True), ("currency", "currents", False),
    ("term premium", "term premia", True), ("crisis", "crises", True), ("treasury", "Treasuries", True),
    ("bond*", "bondholders", True), ("bond*", "vagabond", False), ("*liquidity", "illiquidity", True),
    ("*inflation*", "disinflationary", True), ("dollar*", "dollarization", True), ("dollar*", "petrodollar", False),
    ("on a * basis", "on a daily basis", True), ("on a * basis", "on a basis", False),
    ("fx", "FX", True), ("fx", "effects", False), ("c++", "written in C++", True), ("a.b", "axb", False),
    # 复数：词尾带 * 前缀的也认；es 只跟在 s、x、ch 这些后面；写成复数的只找复数（futures 不是 future）
    ("*coin", "Stablecoins and tokens", True), ("*coin", "a coin", True), ("*coin", "coinage", False),
    ("tax", "Taxes", True), ("branch", "branches", True), ("embargo", "embargoes", True), ("bank", "bankes", False),
    ("futures", "in the future", False), ("wages", "wage growth", False), ("ETF", "bond ETFs", True),
    # 两个字母的缩写没有复数；全大写的只找大写
    ("US", "The paper uses survey data", False), ("US", "This allows us to test", False), ("US", "US banks", True),
    ("US dollar", "the us dollar", True), ("IT", "it is", False),
])
def test_terms_match_whole_words(term, text, found) -> None:
    assert bool(ranking.term_pattern(term).search(text)) is found


def test_ignored_phrases_do_not_count_and_do_not_join_their_neighbors() -> None:
    assert not _points(_score("Rates rose ten basis points on a daily basis"), "topic")
    for phrase in ("on an annual basis", "reviewed on a case-by-case basis", "eroded tax bases", "The market carries a premium"):
        assert not _points(_score(phrase), "topic"), phrase
    assert _points(_score("Basis points and the cross-currency basis"), "topic") == {"currency": 16, "basis": 14}
    joined = '[topics]\nignore = ["very"]\n[topics.weights]\n"high yield" = 5'
    assert not _points(_score("high very yield", joined), "topic")


# ---------------------------------------------------------------- 分数的组成
def test_every_score_is_the_sum_of_its_parts() -> None:
    seen = 0
    for page in sorted(FIXTURES.glob("p*.htm*")):
        text = page.read_text(encoding="utf-8")
        detail = bis.parse_publication_detail(text) if page.name.startswith("paper_") else bis.parse_abstract_page(text)
        for rules in ("", "[jel]\nmax_points = 5", '[topics.weights]\nbank = -90\nrisk = 3', '[jel.weights]\nG = -4\nE = 2'):
            score = scoring.score_paper("Banks, bonds and risk", detail, rules=_rules(rules))
            assert score.total == sum(part.points for part in score.parts) >= 0
            assert all(part.points for part in score.parts) and all(scoring.describe(part) for part in score.parts)
            seen += 1
    assert seen >= 36


def test_topics_count_once_where_they_are_worth_the_most() -> None:
    score = _score("Bonds", keywords=["bond", "swap"], abstract="Bonds, swaps and carry.")
    assert _points(score, "topic") == {"bond*": 16, "swap": 12, "carry": 7}
    assert [part.place for part in score.parts if part.kind == "topic"] == ["title", "keywords", "text"]
    text_first = _score("Bonds", '[topics]\ntext = 3.0', abstract="Bonds")
    assert _points(text_first, "topic") == {"bond*": 24}
    assert not _points(_score(keywords=["yield", "curve"]), "topic"), "两个关键词不能拼成一个短语"


def test_the_most_specific_jel_code_counts() -> None:
    """G28 列在规则里（5 分），就不该拿 G2 的 6 分；没列的 G29 才退回 G2。"""
    assert _points(_score(jel_codes=["G28"]), "jel") == {"G28": 5}
    listed = _score(jel_codes=["G29 - Other"])
    assert _points(listed, "jel") == {"G29": 6} and "G29" in listed.why, "写论文自己的代码"
    assert scoring.describe(listed.parts[0]) == "JEL code G29 (listed as G2)"
    broad = _score(rules="[jel.weights]\nJ = 8", jel_codes=["J31", "J64", "J21"])
    assert broad.why.startswith("JEL matches: J21/J31/J64"), "三个都写成 J 就看不出是哪几个"
    assert _points(_score(jel_codes=["E43", "E44", "Q54"]), "jel") == {"E43": 12}
    assert _points(_score(jel_codes=["not a code", "", "E521"]), "jel") == {}
    score = _score(jel_codes=["E43", "E52", "F31", "G12"])
    assert _points(score, "jel") == {"E43": 12, "E52": 12, "F31": 12} and _points(score, "jel_limit") == {"": -6}


def test_negative_weights_move_papers_down(lang) -> None:
    rules = '[topics.weights]\n"stablecoin*" = -20\nbond = 8\n[jel.weights]\nG2 = -3\nE4 = 10'
    score = _score("Stablecoins and bonds", rules, jel_codes=["G21", "E43"])
    assert score.total == 0
    assert _points(score, "topic") == {"bond": 16, "stablecoin*": -40} and _points(score, "floor") == {"": 17}
    assert lang("Lowered by: G21, stablecoin", "减分项 G21、stablecoin") in score.why


def test_an_abstract_is_complete_only_with_all_four_parts(lang) -> None:
    parts = {"focus": "A.", "contribution": "B.", "findings": "C.", "abstract": "D."}
    label = lang("Complete four-part abstract", "四段式摘要完整")
    assert label in _score(**parts).why
    for name in parts:
        assert label not in _score(**{**parts, name: ""}).why, name


def test_the_best_code_of_a_group_counts_in_any_order() -> None:
    rules = "[jel.weights]\nE43 = 5\nE44 = 9\nE45 = 0"
    for codes in (["E43", "E44"], ["E44", "E43"], ["E45", "E43", "E44"]):
        assert _points(_score(rules=rules, jel_codes=codes), "jel") == {"E44": 9}, codes
    assert not _score(rules=rules, jel_codes=["E45"]).parts


@pytest.mark.parametrize("pages, points, reason", [
    (0, 0, None), (1, 3, ("Concise (1 page)", "篇幅适中（1 页）")), (40, 3, ("Concise (40 pages)", "篇幅适中（40 页）")),
    (41, 0, None), (80, 0, None), (81, -6, ("Long (81 pages)", "篇幅偏长（81 页）")),
])
def test_page_counts_at_the_limits(lang, pages, points, reason) -> None:
    score = _score("Bonds", pdf_pages=pages)
    assert sum(_points(score, "length").values()) == points
    if reason:
        assert lang(*reason) in score.why
    else:
        assert "(" not in score.why and "（" not in score.why


def test_a_score_on_the_threshold_gets_the_higher_label() -> None:
    rules = _rules("[tiers]\nhigh = 45\nmedium = 22")
    assert [scoring.tier(score, rules) for score in (0, 21, 22, 44, 45)] == ["low", "low", "medium", "medium", "high"]


def test_reasons_mention_only_what_applies(lang) -> None:
    little = lang("Little overlap", "关联较弱")
    lowered, topics, codes = lang(("Lowered by", "Topics", "JEL matches"), ("减分项", "主题", "JEL"))
    rules = '[topics.weights]\nbond = 8\ncoin = -5\n[jel.weights]\nE4 = 10\nG2 = -3'
    for title, jel, there in (
        ("Bonds", [], {topics}), ("Banks", ["E43"], {codes}), ("Banks", [], {little}), ("Coins", [], {little, lowered}),
        ("Banks", ["G21"], {little, lowered}), ("Bonds and coins", ["E43", "G21"], {topics, codes, lowered}),
    ):
        why = _score(title, rules, jel_codes=jel).why
        assert {words for words in (little, lowered, topics, codes) if words in why} == there, why


def test_reasons_name_the_custom_focus(lang) -> None:
    assert lang("Little overlap with labor markets", "与labor markets关联较弱") in _score("X", 'description = "labor markets"').why


# ---------------------------------------------------------------- 自己的规则文件
def test_a_partial_file_keeps_everything_else() -> None:
    rules, plain = _rules('[tiers]\nhigh = 60\n[jel.weights]\nj2 = 9'), _rules("")
    assert (rules.high, rules.medium) == (60, 22)
    assert rules.jel == {"J2": 9}, "权重表整张替换"
    assert rules.topics == plain.topics and rules.ignore == plain.ignore


@pytest.mark.parametrize("text, message", [
    ("high = ", "not valid TOML"), ("[tier]\nhigh = 1", "Unknown setting: tier"), ("tiers = 3", "Unknown setting: tiers"),
    ("[tiers]\nhgih = 50", "Unknown setting: [tiers] hgih"), ('[tiers]\nhigh = "50"', '[tiers] high must be a number, not "50"'),
    ("[tiers]\nhigh = true", "must be a number"), ("[tiers]\nhigh = 50.5", "whole number"), ("[tiers]\nhigh = 10", "greater than medium"),
    ("[jel.weights]\nE432 = 5", "E432 is not a JEL code"), ("[jel]\nweights = 5", "must be a table"),
    ('[topics.weights]\n"*" = 5', "“*” has no letters"), ('[topics]\nignore = "x"', "list of phrases"), ("[topics]\ntitle = -1", "negative"),
    ("[topics]\nignore = ['x', 3]", "list of phrases"),
    ("[tiers]\nhigh = 22", "greater than medium"), ("[tiers]\nmedium = 0", "medium greater than 0"),
    ("[length]\nlong_pages = 10", "long_pages"), ("description = 5", "text in quotes"), ("[topics.weights]\nbond = nan", "number"),
    ("[topics]\ntitle = inf", "number"),
    # 这几种以前能通过检查，然后让服务起不来
    ('[topics.weights]\n"-" = 5', "“-” has no letters"), ('[topics]\nignore = ["", "x"]', "“” has no letters"),
    ('[topics]\nignore = ["–"]', "has no letters"), ("[topics.weights]\nfx = 10000000000000000000", "[topics.weights] fx must be between"),
    ("[topics]\ntitle = 1e308", "[topics] title must be between"), (f"[jel.weights]\nE4 = {'9' * 400}", "[jel.weights] E4 must be between"), ("[tiers]\nhigh = 10001", "between -10000 and 10000"),
    # 同一项写两遍：以前要么悄悄只剩一个，要么算两次
    ("[topics.weights]\nFX = 20\nfx = 1", "“FX” and “fx” are the same entry"), ("[jel.weights]\ne4 = 1\nE4 = 2", "same entry"),
    ('[topics.weights]\n"exchange rate" = 1\n"exchange-rate" = 2', "same entry"),
])
def test_a_file_with_a_mistake_is_rejected_with_a_reason(monkeypatch, tmp_path, caplog, text, message) -> None:
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    (tmp_path / "ranking.toml").write_text(text, encoding="utf-8")
    with caplog.at_level(logging.ERROR):
        rules = ranking.load()
    assert rules == _rules(""), "错一处就整份不用"
    assert message in ranking.error() and message in caplog.text
    assert not ranking.is_custom()


def test_values_at_the_limit_are_accepted() -> None:
    rules = _rules("[tiers]\nhigh = 10000\nmedium = 1\n[length]\nshort_pages = 60\nlong_pages = 60\n[topics]\ntext = 0\n[jel]\nmax_groups = -1")
    assert (rules.high, rules.medium, rules.short_pages, rules.long_pages) == (10000, 1, 60, 60)
    assert rules.in_text == 0 and rules.jel_max_groups == 0
    score = scoring.score_paper("Bonds", PaperDetail(abstract="A swap.", jel_codes=["E43"]), rules=rules)
    assert _points(score, "topic") == {"bond*": 16} and not _points(score, "jel"), "一处权重写 0 就是不看这一处"


def test_examples_in_the_readme_work() -> None:
    import re

    for example in re.findall(r"```toml\n(.*?)```", (ROOT / "README.md").read_text(encoding="utf-8"), re.S):
        lines = "\n".join(line.strip() for line in example.splitlines())
        assert _rules(lines).topics != _rules("").topics


def test_where_the_file_comes_from(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    assert ranking.load().high == 45 and not ranking.is_custom() and ranking.file_name() == ""
    (tmp_path / "ranking.toml").write_text("[tiers]\nhigh = 50", encoding="utf-8")
    assert ranking.load().high == 50 and ranking.is_custom()
    named = tmp_path / "mine.toml"
    monkeypatch.setattr(config, "RANKING_FILE", str(named))
    assert ranking.load().high == 45 and ranking.error() == "The file does not exist", "指定了就不悄悄换成别的文件"
    named.write_bytes("[tiers]\nhigh = 55 # caf\u00e9".encode("latin-1"))
    assert ranking.load().high == 45 and "cannot be read" in ranking.error() and str(tmp_path) not in ranking.error()
    monkeypatch.setattr(config, "RANKING_FILE", "")
    (tmp_path / "ranking.toml").unlink()
    (tmp_path / "ranking.toml").mkdir()
    assert ranking.load().high == 45 and "directory" in ranking.error(), "放成了文件夹也要说出来"
    (tmp_path / "ranking.toml").rmdir()
    (tmp_path / "ranking.toml").symlink_to(tmp_path / "gone.toml")
    assert ranking.load().high == 45 and ranking.error() == "The file does not exist"
    monkeypatch.setattr(config, "RANKING_FILE", str(named))
    named.write_text("\ufeff[tiers]\nhigh = 55", encoding="utf-8")
    assert ranking.load().high == 55 and ranking.file_name() == "mine.toml", "Windows 记事本会在开头加 BOM"


# ---------------------------------------------------------------- 重算
@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with db.session(tmp_path / "t.db") as conn:
        for number in ("1400", "1401", "1402"):
            old = number == "1402"
            db.insert_stub(conn, PaperStub(f"/publ/work{number}", number, "Repo markets", teaser="On swaps."), baseline=old)
        db.update_detail(conn, "/publ/work1400", PaperDetail(abstract="Bonds.", findings="F.", jel_codes=["E43"]))
        db.update_score(conn, "/publ/work1401", 1, "Provisional")
        yield conn


def _stored(conn, number: str) -> dict:
    return db.row_to_dict(db.get_paper(conn, f"/publ/work{number}"))


def test_changed_rules_apply_to_stored_papers_once(store, monkeypatch, tmp_path) -> None:
    assert pipeline.rescore(store) == 2
    paper, waiting, untouched = (_stored(store, n) for n in ("1400", "1401", "1402"))
    assert paper["relevance"] == 12 + 18 + 8 + 6 + 3 == sum(part[2] for part in paper["relevance_parts"])
    assert waiting["relevance"] == 18 + 8 and waiting["relevance_why"].startswith("Provisional")
    assert (untouched["relevance"], untouched["relevance_why"]) == (0, ""), "没评过分的不动"
    assert pipeline.rescore(store) == 0, "规则没变就不重算"

    (tmp_path / "ranking.toml").write_text("[topics.weights]\nrepo = 30", encoding="utf-8")
    ranking.load()
    assert pipeline.rescore(store) == 2 and _stored(store, "1400")["relevance"] == 12 + 60 + 6 + 3
    monkeypatch.setattr(i18n, "LANG", "zh")
    assert pipeline.rescore(store) == 2 and "主题词" in _stored(store, "1400")["relevance_why"], "理由跟着界面语言走"


def test_scores_follow_new_scoring_code(store, monkeypatch) -> None:
    """改了打分代码、没改规则文件时，旧论文同样要重算。"""
    pipeline.rescore(store)
    real = scoring.score_paper
    monkeypatch.setattr(scoring, "score_paper", lambda *args, **kwargs: real("The yield curve", *args[1:], **kwargs))
    assert pipeline.rescore(store) == 2 and _stored(store, "1400")["relevance"] == 12 + 24 + 8 + 6 + 3


def test_scores_follow_later_changes_to_a_paper(store, monkeypatch) -> None:
    """打分之后标题、JEL 和页数都可能再变，分数和它的组成要跟着变。"""
    pipeline.rescore(store)
    db.mark_reported(store, ["/publ/work1400", "/publ/work1401"])
    renamed = PaperStub("/publ/work1400", "1400", "Money markets", teaser="On swaps.")
    rest = [PaperStub(f"/publ/work{n}", n, "Repo markets", teaser="On swaps.") for n in ("1401", "1402")]
    # 标题整个换了，正文要重抓一遍；另一篇摘要还没上、JEL 先有了，走 complete_reported
    fake = FakeClient([renamed, *rest], details={
        "/publ/work1400": PaperDetail(abstract="Bonds.", findings="F.", jel_codes=["E43"]),
        "/publ/work1401": PaperDetail(jel_codes=["F31"], pdf_pages=20)})
    use_client(monkeypatch, fake)
    monkeypatch.setattr(config, "MIN_BASELINE_PAPERS", 1)
    assert pipeline.run_check(store, send_email=False).status == "ok"
    paper, waiting = _stored(store, "1400"), _stored(store, "1401")
    assert paper["title"] == "Money markets" and paper["relevance"] == 12 + 8 + 6 + 3
    assert waiting["relevance"] == 12 + 18 + 8 + 3 and waiting["relevance_why"].startswith("Provisional (abstract not available yet); JEL matches: F31")

    db.update_pdf(store, "/publ/work1400", "https://www.bis.org/x.pdf", 90)
    use_client(monkeypatch, FakeClient([], details={}))
    store.execute("UPDATE papers SET pdf_url = '/publ/work1402.pdf' WHERE series = '1402'")
    pipeline.refresh_pdf_links(store, 5)
    assert _stored(store, "1400")["relevance"] == 12 + 8 + 6 + 3 - 6


def test_text_from_an_older_parser_is_not_called_missing(store) -> None:
    """旧解析器只存下一部分的论文会重新排队，但页面上已经有摘要，不能写「尚无摘要」。"""
    store.execute("UPDATE papers SET detail_fetched = 0 WHERE series = '1400'")
    pipeline.rescore(store)
    paper = _stored(store, "1400")
    assert "Provisional" not in paper["relevance_why"] and paper["relevance"] == 12 + 18 + 8 + 6 + 3


def test_fetching_and_rescoring_agree(store, monkeypatch) -> None:
    """侧栏这次缺 JEL 时会保留旧值；首次打分也要用上，否则重算后分数会变。"""
    db.update_partial(store, "/publ/work1402", PaperDetail(jel_codes=["F31"], pdf_pages=30))
    fake = FakeClient([], details={"/publ/work1402": PaperDetail(focus="Q.", findings="N.")})
    pipeline.fetch_and_store_detail(store, fake, "/publ/work1402")
    first = _stored(store, "1402")
    assert first["relevance"] == 12 + 18 + 6 + 3 and "abstract" not in {part[1] for part in first["relevance_parts"]}
    pipeline.rescore(store)
    assert _stored(store, "1402") == first


def test_startup_applies_new_rules_to_an_older_database(monkeypatch, tmp_path) -> None:
    from app.main import app

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "old.db")
    monkeypatch.setattr(config, "RUN_ON_STARTUP", False)
    with db.session(tmp_path / "old.db") as conn:
        db.insert_stub(conn, make_stub("1400"), baseline=True)
        db.update_detail(conn, "/publ/work1400", PaperDetail(abstract="Yield curve."), relevance=99, relevance_why="old")
        conn.execute("ALTER TABLE papers DROP COLUMN relevance_parts")
        conn.execute("DELETE FROM meta WHERE key = 'ranking'")
    with TestClient(app) as site:
        page = site.get("/paper/1400").text
    assert "Medium 35" in page and "“yield curve” in the text" in page


# ---------------------------------------------------------------- 页面
def test_ranking_page_lists_the_rules_in_use(client, monkeypatch, tmp_path, lang) -> None:  # noqa: F811
    page = client.get("/ranking").text
    assert '<a href="/?jel=E43">E43</a> <b>+12</b>' in page and "<b>-6</b>" not in page
    assert "term premium" in page and lang("basis point, on the basis of", "basis point、on the basis of") in page
    monkeypatch.setattr(config, "RANKING_FILE", str(tmp_path / "mine.toml"))
    (tmp_path / "mine.toml").write_text('description = "<b>labor</b>"\n[topics.weights]\nwages = 5', encoding="utf-8")
    ranking.load()
    page = client.get("/ranking").text
    assert "mine.toml" in page and str(tmp_path) not in page
    assert "&lt;b&gt;labor&lt;/b&gt;" in page and "term premium" not in page
    (tmp_path / "mine.toml").write_text("[tiers]\nhigh = 1", encoding="utf-8")
    ranking.load()
    assert lang("mine.toml is not used", "没有采用 mine.toml") in client.get("/ranking").text


def test_paper_page_shows_how_the_score_adds_up(client) -> None:  # noqa: F811
    with db.session() as conn:
        db.insert_stub(conn, PaperStub("/publ/work1400", "1400", "The yield curve", [], "2026-12-01"), baseline=True)
        db.update_detail(conn, "/publ/work1400", PaperDetail(abstract="A.", jel_codes=["E43"], pdf_pages=90))
        pipeline._rank(conn, "/publ/work1400")
    page = client.get("/paper/1400").text
    rows = [("JEL code E43", "+12"), ("“yield curve” in the title", "+24"), ("Has an abstract", "+3"), ("90 pages", "-6")]
    for text, points in rows:
        assert f'<tr><td>{text}</td><td class="num">{points}</td></tr>' in page
    assert '<b>33</b>' in page and 'href="/ranking"' in page


# ---------------------------------------------------------------- 预览工具
spec = importlib.util.spec_from_file_location("ranking_preview", ROOT / "tools" / "ranking_preview.py")
preview = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preview)


def test_preview_compares_without_changing_anything(store, monkeypatch, tmp_path, capsys) -> None:
    pipeline.rescore(store)
    db.update_detail(store, "/publ/work1402", PaperDetail(abstract="Trees."))
    pipeline._rank(store, "/publ/work1402")
    store.commit()
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    before = [tuple(row) for row in store.execute("SELECT * FROM papers")]
    mine = tmp_path / "mine.toml"
    mine.write_text("[topics.weights]\ntree = 60", encoding="utf-8")
    assert preview.main([str(mine), "--limit", "1"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[1].split()[:7] == ["1", "3", "63", "21", "high", "No", "1402"]
    assert "No 1400" not in out and "3 of 3 papers get another score, 3 another rank." in out
    assert "none of these papers" not in out
    assert [tuple(row) for row in store.execute("SELECT * FROM papers")] == before
    store.execute("UPDATE papers SET pub_date = '2026-12-0' || substr(series, 4)")
    store.commit()
    mine.write_text("[topics.weights]\nnothing = 1\n[jel.weights]\nZ = 1\n[structure]\nfindings = 0\nabstract = 0", encoding="utf-8")
    preview.main([str(mine)])
    listed = [line.split()[6] for line in capsys.readouterr().out.splitlines()[1:4]]
    assert listed == ["1402", "1401", "1400"], "同分时新的在前"
    mine.write_text("[tiers]\nhigh = 1", encoding="utf-8")
    assert preview.main([str(mine)]) == 1 and "greater than medium" in capsys.readouterr().err

    # README 的做法：文件已经放进数据目录，网站还没重启。旧分数要取网站现在显示的，不能自己比自己
    placed = tmp_path / "ranking.toml"
    placed.write_text("[tiers]\nhigh = 30\nmedium = 5\n[topics.weights]\ntree = 60\nshrub = 1", encoding="utf-8")
    ranking.load()
    for argv in ([str(placed)], []):
        assert preview.main(argv) == 0
        out = capsys.readouterr().out
        assert out.splitlines()[1].split()[:7] == ["1", "3", "63", "21", "high", "No", "1402"]
        assert "now   high: 1  medium: 1  low: 1" in out, "旧标签按网站正在用的分档"
        assert "Topics found in none of these papers: shrub" in out
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "none" / "x.db")
    assert preview.main([]) == 2 and not (tmp_path / "none").exists()


@pytest.mark.parametrize("content", [b"SQLite format 3\0nonsense", b"", b"not a database at all, just some text"])
def test_preview_names_a_database_it_cannot_read(monkeypatch, tmp_path, capsys, content) -> None:
    (tmp_path / "bis.db").write_bytes(content)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "bis.db")
    assert preview.main([]) == 2
    assert f"Cannot read the database at {tmp_path / 'bis.db'}" in capsys.readouterr().err
