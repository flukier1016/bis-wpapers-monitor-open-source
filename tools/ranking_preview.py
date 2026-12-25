"""See how your papers would rank under other rules, before you use them.

    python tools/ranking_preview.py my-ranking.toml              # compare with the rules in use
    python tools/ranking_preview.py my-ranking.toml --limit 50
    python tools/ranking_preview.py                              # the ranking as it is now

Reads the papers stored by the monitor (DATA_DIR) and changes nothing.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config, db, ranking, scoring  # noqa: E402

LABELS = ("high", "medium", "low")


def stored_papers(path: Path) -> list[dict]:
    """Every paper that has a score, newest first."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM papers WHERE detail_fetched = 1 OR relevance_why != ''"
            " ORDER BY pub_date DESC, CAST(series AS INTEGER) DESC"
        )
        return [db.row_to_dict(row) for row in rows]
    finally:
        conn.close()


def ranked(papers: list[dict], rules: ranking.Rules) -> dict[str, tuple[int, int, str]]:
    """series -> (rank, score, label)"""
    scores = {paper["series"]: scoring.score_stored(paper, rules).total for paper in papers}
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
    current = ranking.current()
    if ranking.error():
        print(f"Note: {ranking.file_name()} is not in use: {ranking.error()}", file=sys.stderr)
    try:
        rules = ranking.read(args.rules) if args.rules else current
    except ranking.RulesError as exc:
        print(f"{args.rules}: {exc}", file=sys.stderr)
        return 1

    papers = stored_papers(config.DB_PATH)
    if not papers:
        print("No stored paper has a score yet.")
        return 0
    before, after = ranked(papers, current), ranked(papers, rules)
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
    print(f"{moved} of {len(papers)} papers change their rank.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
