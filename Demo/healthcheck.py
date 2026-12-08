"""
healthcheck.py — Is a collection process still writing fresh data? (task T15)

Used by the Docker Compose health checks. Exits 0 when the newest row written by
the process is recent enough, 1 otherwise (missing database, table or rows count
as unhealthy), and prints a one-line reason either way.

    python Demo/healthcheck.py collector   # BODS fetch logged in the last 90 s
    python Demo/healthcheck.py countdown   # Countdown response stored in the last 300 s
    python Demo/healthcheck.py worker      # inference cycle finished in the last 120 s (T17)

The collector logs every BODS fetch in raw_payloads, even with --raw none, and
fetches every 25 s. countdown.py skips responses TfL's cache served unchanged, so
its snapshots are 30–90 s apart; the limit is wider. The worker writes no table of its
own: it rewrites WORKER_STATUS_PATH after every cycle.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

try:
    import storage
    from contract import DATA_DIR, DB_PATH, parse_utc
except ModuleNotFoundError:  # imported as Demo.healthcheck from the repository root
    from Demo import storage
    from Demo.contract import DATA_DIR, DB_PATH, parse_utc

# process -> (query for the newest fetched_at, maximum age in seconds)
CHECKS = {
    "collector": ("SELECT MAX(fetched_at) FROM raw_payloads WHERE source = 'bods'", 90.0),
    "countdown": ("SELECT MAX(fetched_at) FROM countdown_snapshots", 300.0),
}
# worker.py (T17) rewrites this file after every cycle (every ~10 s).
WORKER_STATUS_PATH = DATA_DIR / "worker_status.json"
WORKER_MAX_AGE_S = 120.0


def check(name: str, db_path: Path = DB_PATH, now: Optional[datetime] = None, postgres: bool = False) -> tuple[bool, str]:
    """(healthy, reason) for one process."""
    query, max_age = CHECKS[name]
    db_path = Path(db_path)
    if not postgres and not db_path.exists():
        return False, f"{name}: no database at {db_path}"
    try:
        conn = (storage.connect_postgres(readonly=True) if postgres else
                sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=10))
        try:
            newest = conn.execute(query).fetchone()[0]
        finally:
            conn.close()
    except storage.db_errors() as e:
        return False, f"{name}: {e}"
    newest_dt = parse_utc(newest)
    if newest_dt is None:
        return False, f"{name}: nothing written yet"
    age = ((now or datetime.now(timezone.utc)) - newest_dt).total_seconds()
    if age > max_age:
        return False, f"{name}: last write {age:.0f} s ago (limit {max_age:.0f} s)"
    return True, f"{name}: last write {age:.0f} s ago"


def check_worker(status_path: Path = WORKER_STATUS_PATH,
                 now: Optional[datetime] = None) -> tuple[bool, str]:
    """(healthy, reason) for worker.py: a cycle finished recently, with models loaded,
    and its last post to the API (if it had anything to post) did not fail."""
    status_path = Path(status_path)
    try:
        status = json.loads(status_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False, f"worker: no status file at {status_path}"
    except (OSError, ValueError) as e:
        return False, f"worker: unreadable status file: {e}"
    last = parse_utc(status.get("last_cycle_at"))
    if last is None:
        return False, f"worker: no cycle finished yet ({status.get('state')})"
    age = ((now or datetime.now(timezone.utc)) - last).total_seconds()
    if age > WORKER_MAX_AGE_S:
        return False, f"worker: last cycle {age:.0f} s ago (limit {WORKER_MAX_AGE_S:.0f} s)"
    if status.get("state") in {"db_error", "error", "waiting_for_topology", "stopped"}:
        return False, f"worker: {status['state']}"
    if not status.get("models"):
        return False, f"worker: {status.get('state') or 'no models'}"
    if status.get("post_ok") is False:
        return False, f"worker: last post failed: {status.get('last_error')}"
    if status.get("state") in {"db_error", "error", "api_error", "waiting_for_topology", "stopped"}:
        return False, f"worker: {status['state']}"
    return True, f"worker: last cycle {age:.0f} s ago ({status.get('state')})"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("process", choices=sorted([*CHECKS, "worker"]))
    parser.add_argument("--db", type=Path, default=None,
                        help=f"SQLite database (default: {DB_PATH})")
    parser.add_argument("--status", type=Path, default=WORKER_STATUS_PATH,
                        help=f"worker status file (default: {WORKER_STATUS_PATH})")
    args = parser.parse_args(argv)
    if args.process == "worker":
        healthy, reason = check_worker(args.status)
    else:
        healthy, reason = check(args.process, args.db or DB_PATH,
                                postgres=args.db is None and storage.postgres_enabled())
    print(reason)
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main())
