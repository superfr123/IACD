"""
healthcheck.py — Is a collection process still writing fresh data? (task T15)

Used by the Docker Compose health checks. Exits 0 when the newest row written by
the process is recent enough, 1 otherwise (missing database, table or rows count
as unhealthy), and prints a one-line reason either way.

    python Demo/healthcheck.py collector   # BODS fetch logged in the last 90 s
    python Demo/healthcheck.py countdown   # Countdown response stored in the last 300 s

The collector logs every BODS fetch in raw_payloads, even with --raw none, and
fetches every 25 s. countdown.py skips responses TfL's cache served unchanged, so
its snapshots are 30–90 s apart; the limit is wider.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

try:
    from contract import DB_PATH, parse_utc
except ModuleNotFoundError:  # imported as Demo.healthcheck from the repository root
    from Demo.contract import DB_PATH, parse_utc

# process -> (query for the newest fetched_at, maximum age in seconds)
CHECKS = {
    "collector": ("SELECT MAX(fetched_at) FROM raw_payloads WHERE source = 'bods'", 90.0),
    "countdown": ("SELECT MAX(fetched_at) FROM countdown_snapshots", 300.0),
}


def check(name: str, db_path: Path = DB_PATH, now: Optional[datetime] = None) -> tuple[bool, str]:
    """(healthy, reason) for one process."""
    query, max_age = CHECKS[name]
    db_path = Path(db_path)
    if not db_path.exists():
        return False, f"{name}: no database at {db_path}"
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=10)
        try:
            newest = conn.execute(query).fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as e:
        return False, f"{name}: {e}"
    newest_dt = parse_utc(newest)
    if newest_dt is None:
        return False, f"{name}: nothing written yet"
    age = ((now or datetime.now(timezone.utc)) - newest_dt).total_seconds()
    if age > max_age:
        return False, f"{name}: last write {age:.0f} s ago (limit {max_age:.0f} s)"
    return True, f"{name}: last write {age:.0f} s ago"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("process", choices=sorted(CHECKS))
    parser.add_argument("--db", type=Path, default=DB_PATH,
                        help=f"SQLite database (default: {DB_PATH})")
    args = parser.parse_args(argv)
    healthy, reason = check(args.process, args.db)
    print(reason)
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main())
