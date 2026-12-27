"""Write a digest from the stored papers. Nothing is sent and nothing is marked as reported.

    python tools/digest.py                                  # the latest digest as plain text
    python tools/digest.py --format html > digest.html
    python tools/digest.py --format eml > digest.eml        # the complete email; opens in a mail client
    python tools/digest.py --waiting                        # papers that are still to be reported
    python tools/digest.py --papers 1404 1403

Reads the database of the monitor (DATA_DIR) and does not connect to BIS or a mail server.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config, db, mailer, render  # noqa: E402


def email(papers: list[dict], checked: str) -> str:
    """The message exactly as it would go to the mail server."""
    message = mailer.build_digest(papers, checked=checked)
    if not config.MAIL_TO:
        message.replace_header("To", "(MAIL_TO is not set)")
    return message.as_string()


FORMATS = {
    "txt": lambda papers, checked: render.to_text(papers, checked=checked),
    "md": lambda papers, checked: render.to_markdown(papers, checked=checked),
    "html": lambda papers, checked: render.to_html(papers, checked=checked),
    "eml": email,
}


def choose(conn, args: argparse.Namespace) -> tuple[list[dict], str]:
    """The papers to include, and when they were found if that is known."""
    if not (args.papers or args.waiting):
        papers, finished = db.latest_digest(conn)
        return papers, f"{render.local_time(finished)} ({config.TIMEZONE})" if finished else ""
    if args.waiting:
        rows = db.unreported(conn)
    else:
        numbers = list(dict.fromkeys(args.papers))
        rows = [db.get_paper(conn, f"/publ/work{number}") for number in numbers]
        if missing := [number for number, row in zip(numbers, rows) if row is None]:
            raise SystemExit(f"Not in the database: {', '.join(missing)}")
    return sorted((db.row_to_dict(row) for row in rows), key=lambda paper: -paper["relevance"]), ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write a digest from the stored papers. Nothing is sent.")
    parser.add_argument("--format", choices=FORMATS, default="txt", help="default: txt")
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--waiting", action="store_true", help="papers that are still to be reported")
    which.add_argument("--papers", nargs="+", metavar="NUMBER", help="these working papers")
    args = parser.parse_args(argv)

    if not config.DB_PATH.is_file():
        print(f"There is no database at {config.DB_PATH}. Run a check first, or set DATA_DIR.", file=sys.stderr)
        return 2
    try:
        conn = db.connect_read_only(config.DB_PATH)
        try:
            papers, checked = choose(conn, args)
        finally:
            conn.close()
    except sqlite3.Error as error:
        print(f"Cannot read the database at {config.DB_PATH}: {error}", file=sys.stderr)
        return 2
    if not papers:
        print("No papers to report.", file=sys.stderr)
        return 1
    sys.stdout.write(FORMATS[args.format](papers, checked))
    return 0


if __name__ == "__main__":
    sys.exit(main())
