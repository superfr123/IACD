"""
countdown.py — TfL Countdown predictions and line disruptions logger (task T04).

Runs beside collector.py as a separate process and writes to the same SQLite
database, so the GPS collection never has to stop. Nothing is overwritten:
T18 needs to know what Countdown predicted for a given bus and stop at a given
time, to compare it with our model against the observed arrival.

Tables:
    countdown_snapshots    one row per stored Arrivals response
    countdown_predictions  one row per (bus, stop) prediction in that response
    line_disruptions       one row per distinct disruption, with first/last seen

Arrivals:    GET /Line/38,73,158/Arrivals every 30 s (predictions up to 30 min
             ahead). TfL refreshes them about every 30 s, and its CDN serves cached
             copies (sometimes older than one already seen), so a response is stored
             only when its TfL `timestamp` is newer than every stored one.
Disruptions: GET /Line/{line}/Disruption for each line every 5 min. Disruption
             records carry no line id, hence one call per line.

TfL `vehicleId` equals BODS `vehicle_ref` and `naptanId` is the stop's ATCO code,
so predictions join to vehicle_observations / route_stops directly. TfL `tripId`
usually equals BODS `vehicle_journey_ref` but not always (27 of 41 buses on
2026-12-06), so join on vehicle and stop, not on trip.

Run in a second PowerShell window, with the same IACD_DATA_DIR as the collector:
    $env:IACD_DATA_DIR = "C:\\IACD_data"
    python Demo/countdown.py              # continuous; Ctrl+C to stop
    python Demo/countdown.py --once       # one arrivals and one disruptions poll
    python Demo/countdown.py --raw none   # don't archive raw JSON (default: gzip)
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path
from typing import Optional

import requests

try:
    import collector
    import storage
    from contract import DB_PATH, env_seconds, parse_utc
except ModuleNotFoundError:  # imported as Demo.countdown from the repository root
    from Demo import collector, storage
    from Demo.contract import DB_PATH, env_seconds, parse_utc

# Defaults; COUNTDOWN_INTERVAL_S and DISRUPTIONS_INTERVAL_S in the environment override
# them (NFR-02), down to these minimums (anonymous TfL use is rate-limited, docs/validacao.md).
ARRIVALS_INTERVAL_S    = 30
DISRUPTIONS_INTERVAL_S = 300
ARRIVALS_MIN_INTERVAL_S    = 10
DISRUPTIONS_MIN_INTERVAL_S = 60

log = logging.getLogger("countdown")

SCHEMA = """
CREATE TABLE IF NOT EXISTS countdown_snapshots (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    fetched_at     TEXT    NOT NULL,     -- our poll, same format as vehicle_observations
    tfl_timestamp  TEXT,                 -- when TfL produced the predictions; NULL if none
    lines          TEXT    NOT NULL,     -- e.g. '38,73,158'
    n_predictions  INTEGER NOT NULL,
    raw_payload_id INTEGER REFERENCES raw_payloads(id)
);

CREATE TABLE IF NOT EXISTS countdown_predictions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id       INTEGER NOT NULL REFERENCES countdown_snapshots(id),
    tfl_timestamp     TEXT    NOT NULL,  -- prediction made at (copied from the snapshot)
    line_ref          TEXT    NOT NULL,
    direction         TEXT,              -- 'outbound' | 'inbound'
    vehicle_ref       TEXT,              -- TfL vehicleId = BODS vehicle_ref
    trip_id           TEXT,              -- TfL tripId (usually = vehicle_journey_ref)
    atco_code         TEXT,              -- TfL naptanId
    time_to_station_s INTEGER,
    expected_arrival  TEXT,
    destination_name  TEXT
);

CREATE INDEX IF NOT EXISTS idx_cd_vehicle_stop
    ON countdown_predictions(vehicle_ref, atco_code, tfl_timestamp);
CREATE INDEX IF NOT EXISTS idx_cd_line_time
    ON countdown_predictions(line_ref, tfl_timestamp);

CREATE TABLE IF NOT EXISTS line_disruptions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    line_ref       TEXT NOT NULL,
    category       TEXT,                 -- e.g. 'RealTime', 'PlannedWork', 'Information'
    type           TEXT,                 -- e.g. 'lineInfo', 'stopInfo'
    description    TEXT NOT NULL,
    created        TEXT NOT NULL,        -- '' when TfL gives none
    last_update    TEXT,
    affected_stops TEXT,                 -- comma-separated ATCO codes, when TfL lists them
    first_seen_at  TEXT NOT NULL,
    last_seen_at   TEXT NOT NULL,
    UNIQUE(line_ref, created, description)
);
"""

PREDICTION_COLUMNS = ("snapshot_id", "tfl_timestamp", "line_ref", "direction", "vehicle_ref",
                      "trip_id", "atco_code", "time_to_station_s", "expected_arrival",
                      "destination_name")


def _utc(ts) -> Optional[str]:
    """TfL timestamp → 'YYYY-MM-DDTHH:MM:SS+00:00', the format of recorded_at."""
    dt = parse_utc(ts)
    return dt.isoformat(timespec="seconds") if dt else None


def open_db(db_path: Optional[Path] = None):
    conn = collector.open_db(db_path)   # collector tables, including raw_payloads
    if not storage.is_postgres(conn):
        conn.executescript(SCHEMA)
        conn.commit()
    return conn


def fetch_json(path: str) -> Optional[tuple[bytes, object]]:
    """GET a TfL endpoint. Returns (raw bytes, parsed JSON), or None after logging why."""
    try:
        resp = requests.get(collector.TFL_BASE_URL + path,
                            headers=collector.TFL_HEADERS, timeout=(5, 20))
    except requests.RequestException as e:
        log.error("TfL network error for %s: %s", path, e)
        return None
    if resp.status_code != 200:
        log.error("TfL HTTP %s for %s", resp.status_code, path)
        return None
    try:
        return resp.content, resp.json()
    except ValueError as e:
        log.error("TfL invalid JSON for %s: %s", path, e)
        return None


# --------------------------------------------------------------------------
# Arrivals (Countdown)
# --------------------------------------------------------------------------
def parse_arrivals(data) -> list[dict]:
    rows = []
    for p in data if isinstance(data, list) else []:
        rows.append({
            "tfl_timestamp":     _utc(p.get("timestamp")),
            "line_ref":          p.get("lineId") or p.get("lineName"),
            "direction":         p.get("direction") or None,
            "vehicle_ref":       p.get("vehicleId") or None,
            "trip_id":           p.get("tripId") or None,
            "atco_code":         p.get("naptanId") or None,
            "time_to_station_s": p.get("timeToStation"),
            "expected_arrival":  _utc(p.get("expectedArrival")),
            "destination_name":  p.get("destinationName") or None,
        })
    return rows


def store_arrivals(conn, content: bytes, data, fetched_at: str, lines: list[str],
                   raw_mode: str = "gzip") -> Optional[int]:
    """Store one Arrivals response. Returns the snapshot id, or None if the response
    is not newer than the newest one stored. TfL's CDN sometimes serves an older
    cached copy after a newer one, so comparing with the last response is not enough."""
    rows = [r for r in parse_arrivals(data) if r["line_ref"] and r["tfl_timestamp"]]
    tfl_ts = max((r["tfl_timestamp"] for r in rows), default=None)
    if tfl_ts is not None:
        newest = conn.execute("SELECT MAX(tfl_timestamp) FROM countdown_snapshots").fetchone()[0]
        if newest is not None and tfl_ts <= newest:
            return None

    line_list = ",".join(lines)
    path = (collector._persist_raw(f"tfl_arrivals_{collector._utc_compact()}.json",
                                   content, raw_mode) if rows else None)
    raw_id = storage.insert_id(conn,
        """INSERT INTO raw_payloads (source, line_ref, direction, fetched_at,
                                     file_path, byte_size, content_type)
           VALUES ('tfl_arrivals', ?, NULL, ?, ?, ?, 'application/json')""",
        (line_list, fetched_at, str(path) if path else "", len(content)))
    snapshot_id = storage.insert_id(conn,
        """INSERT INTO countdown_snapshots (fetched_at, tfl_timestamp, lines,
                                           n_predictions, raw_payload_id)
           VALUES (?, ?, ?, ?, ?)""",
        (fetched_at, tfl_ts, line_list, len(rows), raw_id))
    conn.executemany(
        f"INSERT INTO countdown_predictions ({', '.join(PREDICTION_COLUMNS)}) "
        f"VALUES ({', '.join('?' * len(PREDICTION_COLUMNS))})",
        [(snapshot_id, *(r[c] for c in PREDICTION_COLUMNS[1:])) for r in rows])
    conn.commit()
    return snapshot_id


def poll_arrivals(conn, raw_mode: str, lines: list[str]) -> bool:
    fetched_at = collector._utc_iso()
    got = fetch_json(f"Line/{','.join(lines)}/Arrivals")
    if got is None:
        return False
    content, data = got
    snapshot_id = store_arrivals(conn, content, data, fetched_at, lines, raw_mode)
    if snapshot_id is None:
        log.debug("Arrivals unchanged since the last stored response (TfL cache)")
    else:
        n, ts = conn.execute("SELECT n_predictions, tfl_timestamp FROM countdown_snapshots "
                             "WHERE id = ?", (snapshot_id,)).fetchone()
        log.info("Arrivals: stored %d predictions (TfL timestamp %s)", n, ts)
    return True


# --------------------------------------------------------------------------
# Disruptions
# --------------------------------------------------------------------------
def store_disruptions(conn, line_ref: str, content: bytes, data, fetched_at: str) -> tuple[int, int]:
    """Record the disruptions currently listed for one line. Returns (listed, new)."""
    conn.execute(
        """INSERT INTO raw_payloads (source, line_ref, direction, fetched_at,
                                     file_path, byte_size, content_type)
           VALUES ('tfl_disruption', ?, NULL, ?, '', ?, 'application/json')""",
        (line_ref, fetched_at, len(content)))
    listed = new = 0
    for d in data if isinstance(data, list) else []:
        description = (d.get("description") or "").strip()
        if not description:
            continue
        created = _utc(d.get("created")) or ""
        stops = ",".join(s.get("naptanId") or s.get("id") or ""
                         for s in d.get("affectedStops") or [] if isinstance(s, dict))
        known = conn.execute(
            "SELECT 1 FROM line_disruptions WHERE line_ref = ? AND created = ? AND description = ?",
            (line_ref, created, description)).fetchone()
        conn.execute(
            """INSERT INTO line_disruptions (line_ref, category, type, description, created,
                                             last_update, affected_stops,
                                             first_seen_at, last_seen_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(line_ref, created, description) DO UPDATE SET
                   category = excluded.category, type = excluded.type,
                   last_update = excluded.last_update,
                   affected_stops = excluded.affected_stops,
                   last_seen_at = excluded.last_seen_at""",
            (line_ref, d.get("category"), d.get("type"), description, created,
             _utc(d.get("lastUpdate")), stops or None, fetched_at, fetched_at))
        listed += 1
        new += known is None
    conn.commit()
    return listed, new


def poll_disruptions(conn, lines: list[str]) -> None:
    for line_ref in lines:
        fetched_at = collector._utc_iso()
        got = fetch_json(f"Line/{line_ref}/Disruption")
        if got is None:
            continue
        listed, new = store_disruptions(conn, line_ref, got[0], got[1], fetched_at)
        if new or listed:
            log.info("Disruptions line %s: %d listed, %d new", line_ref, listed, new)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--once", action="store_true",
                        help="One arrivals poll and one disruptions poll, then exit")
    parser.add_argument("--raw", choices=collector.RAW_MODES, default="gzip",
                        help="Raw Arrivals archive: gzip (default, ~60 KB per response), "
                             "full (~600 KB) or none")
    parser.add_argument("--db", type=Path, default=None,
                        help=f"SQLite database (default: {DB_PATH})")
    args = parser.parse_args(argv)
    lines = list(collector.PILOT_LINES)
    try:
        arrivals_s = env_seconds("COUNTDOWN_INTERVAL_S", ARRIVALS_INTERVAL_S, ARRIVALS_MIN_INTERVAL_S)
        disruptions_s = env_seconds("DISRUPTIONS_INTERVAL_S", DISRUPTIONS_INTERVAL_S,
                                    DISRUPTIONS_MIN_INTERVAL_S)
    except ValueError as e:
        log.error("%s", e)
        return 2

    conn = open_db(args.db)
    log.info("Database = %s", "PostgreSQL" if storage.is_postgres(conn) else args.db or DB_PATH)
    log.info("Arrivals every %gs, disruptions every %gs, lines %s, raw archive: %s",
             arrivals_s, disruptions_s, ",".join(lines), args.raw)
    next_disruptions = 0.0
    failures = 0
    try:
        while True:
            started = time.monotonic()
            try:
                if conn is None:
                    conn = open_db(args.db)
                ok = poll_arrivals(conn, args.raw, lines)
                conn.commit()
                failures = failures + 1 if ok is False else 0
            except Exception:
                log.exception("arrivals poll failed; will retry next cycle")
                conn = storage.recover_connection(conn)
                failures += 1
            if started >= next_disruptions:
                try:
                    if conn is None:
                        conn = open_db(args.db)
                    poll_disruptions(conn, lines)
                    conn.commit()
                except Exception:
                    log.exception("disruptions poll failed; will retry next cycle")
                    conn = storage.recover_connection(conn)
                next_disruptions = started + disruptions_s
            if args.once:
                return 0
            delay = collector.retry_interval(arrivals_s, failures)
            if failures:
                log.warning("Countdown backoff: next cycle in up to %gs", delay)
            time.sleep(max(0.0, delay - (time.monotonic() - started)))
    except KeyboardInterrupt:
        log.info("Interrupted; closing DB.")
        return 0
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    sys.exit(main())
