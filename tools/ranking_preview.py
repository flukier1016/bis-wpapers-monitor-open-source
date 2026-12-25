"""See how your papers would rank under other rules, before you use them.

    python tools/ranking_preview.py my-ranking.toml              # compare with what the site shows now
    python tools/ranking_preview.py my-ranking.toml --limit 50
    python tools/ranking_preview.py                              # what the next restart would change

Reads the papers stored by the monitor (DATA_DIR) and changes nothing. "was" is the stored
score, so it does not matter whether the file is already in the data directory.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import Counter
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config, db, ranking, scoring  # noqa: E402

LABELS = ("high", "medium", "low")


Ranked = dict[str, tuple[int, int, str]]        # series -> (rank, score, label)


def read_store(path: Path) -> tuple[list[dict], list[int]]:
    """Every paper that has a score, newest first, and the lowest scores for High and Medium on the site."""
    conn = db.connect_read_only(path)
    try:
        rows = conn.execute(
            "SELECT * FROM papers WHERE detail_fetched = 1 OR relevance_why != ''"
            " ORDER BY pub_date DESC, CAST(series AS INTEGER) DESC"
        )
        papers = [db.row_to_dict(row) for row in rows]
        return papers, [int(number) for number in db.get_meta(conn, "tiers").split()]
    finally:
        conn.close()


def ranked(scores: dict[str, int], rules: ranking.Rules) -> Ranked:
    order = sorted(scores, key=lambda series: -scores[series])          # equal scores stay newest first
    return {series: (rank, scores[series], scoring.tier(scores[series], rules)) for rank, series in enumerate(order, 1)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Preview the ranking of stored papers under other rules.")
    parser.add_argument("rules", nargs="?", type=Path, help="a file like app/ranking.toml")
    parser.add_argument("--limit", type=int, default=20, help="how many papers to list (default: 20)")
    args = parser.parse_args(argv)

    if not config.DB_PATH.is_file():
        print(f"There is no database at {config.DB_PATH}. Run a check first, or set DATA_DIR.", file=sys.stderr)
        return 2
    rules = ranking.current()
    if ranking.error() and not args.rules:
        print(f"Note: {ranking.file_name()} is not in use: {ranking.error()}", file=sys.stderr)
    try:
        if args.rules:
            rules = ranking.read(args.rules)
    except ranking.RulesError as exc:
        print(f"{args.rules}: {exc}", file=sys.stderr)
        return 1

    try:
        papers, tiers = read_store(config.DB_PATH)
    except sqlite3.Error as error:
        print(f"Cannot read the database at {config.DB_PATH}: {error}", file=sys.stderr)
        return 2
    if not papers:
        print("No stored paper has a score yet.")
        return 0
    shown = replace(rules, high=tiers[0], medium=tiers[1]) if len(tiers) == 2 else rules
    scores = {paper["series"]: scoring.score_stored(paper, rules) for paper in papers}
    before = ranked({paper["series"]: paper["relevance"] for paper in papers}, shown)
    after = ranked({series: score.total for series, score in scores.items()}, rules)
    titles = {paper["series"]: paper["title"] for paper in papers}

    print(f"{'rank':>4}  {'was':>4}  {'score':>5}  {'was':>4}  {'label':<6}  paper")
    for series in list(after)[: max(args.limit, 0)]:
        rank, score, label = after[series]
        old_rank, old_score, _old_label = before[series]
        print(f"{rank:>4}  {old_rank:>4}  {score:>5}  {old_score:>4}  {label:<6}  No {series}  {titles[series][:70]}")

    print()
    for name, result in (("now", before), ("then", after)):
        count = Counter(label for _rank, _score, label in result.values())
        print(f"{name:<4}  " + "  ".join(f"{label}: {count[label]}" for label in LABELS))
    moved = sum(before[series][0] != after[series][0] for series in after)
    rescored = sum(before[series][1] != after[series][1] for series in after)
    print(f"{rescored} of {len(papers)} papers get another score, {moved} another rank.")

    # A typo or a plural makes a topic useless without any other sign
    found = {part.name for score in scores.values() for part in score.parts if part.kind == "topic"}
    if unused := [term for term, weight in rules.topics.items() if weight and term not in found]:
        print(f"Topics found in none of these papers: {', '.join(unused)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
