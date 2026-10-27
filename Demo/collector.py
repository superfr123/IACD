"""
collector.py — Minimum ingestion worker for IACD London Bus (PL1).

Role in the architecture (README §3 Mermaid):
    External APIs ──► [THIS COLLECTOR] ──► SQLite + data/raw/

What it does, in order:
    1. Bootstraps STATIC TfL topology once per run for pilot lines 38/73/158
       (outbound + inbound) via `/Line/{id}/Route/Sequence/{direction}`.
    2. Polls BODS SIRI-VM `/datafeed/?operatorRef=TFLO` (ALL London buses)
       every BODS_POLL_INTERVAL_SEC, then filters client-side to pilot lines
       using `PublishedLineName` — NOT the `LineRef` query parameter.

       Why? Empirically verified 2026-10-27: BODS's `?lineRef=38` filters on
       TfL's internal numeric route ID, which does NOT correspond to the
       public route number. `lineRef=38` returned 11 vehicles, all of which
       had PublishedLineName='W6' (route W6 in Enfield, 6–10 km north of
       route 38). Zero real route-38 buses were returned.
       Evidence: `python inspect_db.py` output from that date.

    3. Persists:
         • Raw XML/JSON payloads  → data/raw/<source>_<ts>.{xml,json}
         • Metadata + parsed rows → data/bus_data.db (SQLite)

       For BODS rows, the `line_ref` column stores `PublishedLineName` (the
       public route number, e.g. "38"). This makes `vehicle_observations`
       joinable with `route_stops` on `line_ref`, because TfL Route Sequence
       also keys routes by public number.

Explicit NON-goals (PL1 scope):
    • No ML training / inference.
    • No Docker / K8s.
    • No delay computation (SIRI-VM `Delay` is null for TFLO — see report Q5).
      We persist the primitives needed by a PL2 worker.

Usage:
    python collector.py --once      # one-shot snapshot (best for a demo)
    python collector.py             # continuous polling loop (Ctrl+C to stop)
"""
from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import requests

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
BODS_BASE_URL = "https://data.bus-data.dft.gov.uk/api/v1/"
BODS_API_KEY  = "27324830c1ceac2386712af983bdcb40cfa9fc2f"   # public demo key
BODS_HEADERS  = {"Authorization": f"Token {BODS_API_KEY}"}
TFL_BASE_URL  = "https://api.tfl.gov.uk/"
TFL_HEADERS   = {"User-Agent": "IACD-LondonBus-Collector/1.0"}

TFL_OPERATOR_REF   = "TFLO"
PILOT_LINES        = ["38", "73", "158"]        # PUBLIC route numbers
PILOT_DIRECTIONS   = ["outbound", "inbound"]
BODS_POLL_INTERVAL = 25  # seconds — inside the validated 20–30 s window

DATA_DIR = Path(__file__).resolve().parent / "data"
RAW_DIR  = DATA_DIR / "raw"
DB_PATH  = DATA_DIR / "bus_data.db"

SIRI_NS = {"siri": "http://www.siri.org.uk/siri"}

# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%SZ",
)
log = logging.getLogger("collector")
logging.getLogger("urllib3").setLevel(logging.WARNING)


# --------------------------------------------------------------------------
# Utilities
# --------------------------------------------------------------------------
def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _utc_compact() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _to_float(val) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# SQLite schema
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_payloads (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    source       TEXT    NOT NULL,          -- 'bods' | 'tfl'
    line_ref     TEXT,                      -- TfL: public number; BODS: NULL (whole-TFLO fetch)
    direction    TEXT,                      -- TfL: outbound/inbound; BODS: NULL
    fetched_at   TEXT    NOT NULL,
    file_path    TEXT    NOT NULL,
    byte_size    INTEGER,
    content_type TEXT
);

CREATE TABLE IF NOT EXISTS vehicle_observations (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    fetched_at          TEXT    NOT NULL,
    recorded_at         TEXT,
    line_ref            TEXT,               -- = PublishedLineName (public number)
    published_line_name TEXT,               -- kept for clarity / audit
    vehicle_ref         TEXT,
    operator_ref        TEXT,
    direction_ref       TEXT,               -- BODS' DirectionRef ('1' | '2')
    destination_name    TEXT,
    bearing             REAL,
    latitude            REAL,
    longitude           REAL,
    raw_payload_id      INTEGER REFERENCES raw_payloads(id)
);

CREATE INDEX IF NOT EXISTS idx_veh_line_fetched
    ON vehicle_observations(line_ref, fetched_at);
CREATE INDEX IF NOT EXISTS idx_veh_vehicle
    ON vehicle_observations(vehicle_ref);

-- Static topology from TfL. WGS84 (EPSG:4326) decimal degrees ONLY.
CREATE TABLE IF NOT EXISTS route_stops (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    line_ref       TEXT    NOT NULL,        -- public number (matches TfL /Line/{id})
    direction      TEXT    NOT NULL,
    branch_index   INTEGER NOT NULL,
    sequence_order INTEGER NOT NULL,
    atco_code      TEXT,
    stop_name      TEXT,
    latitude       REAL,
    longitude      REAL,
    fetched_at     TEXT    NOT NULL,
    UNIQUE(line_ref, direction, branch_index, sequence_order)
);

CREATE INDEX IF NOT EXISTS idx_stops_line_dir
    ON route_stops(line_ref, direction, branch_index, sequence_order);
"""


def open_db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def _persist_raw(filename: str, content: bytes) -> Path:
    path = RAW_DIR / filename
    path.write_bytes(content)
    return path


# --------------------------------------------------------------------------
# TfL static topology bootstrap (unchanged)
# --------------------------------------------------------------------------
def fetch_tfl_route_sequence(line_ref: str, direction: str) -> Optional[dict]:
    url = f"{TFL_BASE_URL}Line/{line_ref}/Route/Sequence/{direction}"
    try:
        resp = requests.get(url, headers=TFL_HEADERS, timeout=(5, 15))
    except requests.RequestException as e:
        log.error("TfL network error %s/%s: %s", line_ref, direction, e)
        return None
    if resp.status_code != 200:
        log.error("TfL HTTP %s for %s/%s", resp.status_code, line_ref, direction)
        return None
    try:
        return resp.json()
    except ValueError as e:
        log.error("TfL invalid JSON %s/%s: %s", line_ref, direction, e)
        return None


def store_route_sequence(conn, line_ref, direction, data, fetched_at) -> int:
    """Upsert every stop across every stopPointSequence (branch)."""
    sequences = data.get("stopPointSequences") or []
    inserted = 0
    for branch_idx, seq in enumerate(sequences):
        for order, stop in enumerate(seq.get("stopPoint") or []):
            conn.execute(
                """INSERT INTO route_stops
                       (line_ref, direction, branch_index, sequence_order,
                        atco_code, stop_name, latitude, longitude, fetched_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(line_ref, direction, branch_index, sequence_order)
                   DO UPDATE SET
                       atco_code  = excluded.atco_code,
                       stop_name  = excluded.stop_name,
                       latitude   = excluded.latitude,
                       longitude  = excluded.longitude,
                       fetched_at = excluded.fetched_at""",
                (line_ref, direction, branch_idx, order,
                 stop.get("id"), stop.get("name"),
                 _to_float(stop.get("lat")), _to_float(stop.get("lon")),
                 fetched_at),
            )
            inserted += 1
    conn.commit()
    return inserted


def bootstrap_topology(conn) -> None:
    log.info("Bootstrapping TfL topology for %s ...", PILOT_LINES)
    for line in PILOT_LINES:
        for direction in PILOT_DIRECTIONS:
            fetched_at = _utc_iso()
            data = fetch_tfl_route_sequence(line, direction)
            if data is None:
                continue

            raw = json.dumps(data).encode("utf-8")
            path = _persist_raw(
                f"tfl_sequence_{line}_{direction}_{_utc_compact()}.json", raw
            )
            conn.execute(
                """INSERT INTO raw_payloads
                       (source, line_ref, direction, fetched_at,
                        file_path, byte_size, content_type)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                ("tfl", line, direction, fetched_at,
                 str(path), len(raw), "application/json"),
            )
            n = store_route_sequence(conn, line, direction, data, fetched_at)
            log.info("  topology %-4s %-8s → %3d stops", line, direction, n)
    log.info("Topology bootstrap complete.")


# --------------------------------------------------------------------------
# BODS SIRI-VM polling — whole-TFLO fetch, filter by PublishedLineName
# --------------------------------------------------------------------------
def fetch_all_tflo() -> Optional[bytes]:
    """Fetch ALL TFLO vehicles.

    Do NOT add a `lineRef` query parameter. Verified empirically (2026-10-27)
    that BODS's `lineRef` filters on TfL's internal numeric route ID, which
    does NOT correspond to the public route number — `lineRef=38` returns
    route W6 vehicles. We filter client-side on `PublishedLineName` instead.
    """
    try:
        resp = requests.get(
            f"{BODS_BASE_URL}datafeed/",
            headers=BODS_HEADERS,
            params={"operatorRef": TFL_OPERATOR_REF},
            timeout=(10, 60),
        )
    except requests.RequestException as e:
        log.error("BODS network error: %s", e)
        return None
    if resp.status_code != 200:
        log.error("BODS HTTP %s", resp.status_code)
        return None
    return resp.content


def parse_bods_vehicles(xml_bytes: bytes) -> list[dict]:
    """Parse SIRI-VM into flat dicts. `Delay` deliberately not extracted."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        log.error("Malformed SIRI-VM: %s", e)
        return []

    out: list[dict] = []
    for activity in root.findall(".//siri:VehicleActivity", SIRI_NS):
        mvj = activity.find("siri:MonitoredVehicleJourney", SIRI_NS)
        if mvj is None:
            continue

        loc = mvj.find("siri:VehicleLocation", SIRI_NS)
        lat = lon = None
        if loc is not None:
            lat = _to_float(loc.findtext("siri:Latitude", None, SIRI_NS))
            lon = _to_float(loc.findtext("siri:Longitude", None, SIRI_NS))
        if lat is None or lon is None:
            continue

        out.append({
            "recorded_at":         activity.findtext("siri:RecordedAtTime", None, SIRI_NS),
            "line_ref":            mvj.findtext("siri:LineRef", None, SIRI_NS),
            "published_line_name": mvj.findtext("siri:PublishedLineName", None, SIRI_NS),
            "vehicle_ref":         mvj.findtext("siri:VehicleRef", None, SIRI_NS),
            "operator_ref":        mvj.findtext("siri:OperatorRef", None, SIRI_NS),
            "direction_ref":       mvj.findtext("siri:DirectionRef", None, SIRI_NS),
            "destination_name":    mvj.findtext("siri:DestinationName", None, SIRI_NS),
            "bearing":             _to_float(mvj.findtext("siri:Bearing", None, SIRI_NS)),
            "latitude":            lat,
            "longitude":           lon,
        })
    return out


def poll_all_pilot_lines(conn) -> int:
    """One whole-TFLO fetch → save raw → parse → filter → insert."""
    fetched_at = _utc_iso()
    xml_bytes = fetch_all_tflo()
    if xml_bytes is None:
        return 0

    path = _persist_raw(f"bods_tflo_{_utc_compact()}.xml", xml_bytes)
    cur = conn.execute(
        """INSERT INTO raw_payloads
               (source, line_ref, direction, fetched_at,
                file_path, byte_size, content_type)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        ("bods", None, None, fetched_at, str(path),
         len(xml_bytes), "application/xml"),
    )
    raw_id = cur.lastrowid

    # Parse once, filter by the AUTHORITATIVE field
    parsed = parse_bods_vehicles(xml_bytes)
    pilot = [v for v in parsed if v.get("published_line_name") in PILOT_LINES]

    rows = [
        (
            fetched_at,
            v["recorded_at"],
            v["published_line_name"],   # line_ref column = public route number
            v["published_line_name"],   # published_line_name column = same
            v["vehicle_ref"],
            v["operator_ref"],
            v["direction_ref"],
            v["destination_name"],
            v["bearing"],
            v["latitude"],
            v["longitude"],
            raw_id,
        )
        for v in pilot
    ]
    if rows:
        conn.executemany(
            """INSERT INTO vehicle_observations
                   (fetched_at, recorded_at, line_ref, published_line_name,
                    vehicle_ref, operator_ref, direction_ref, destination_name,
                    bearing, latitude, longitude, raw_payload_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )
    conn.commit()

    # Per-line breakdown for the log
    by_line: dict[str, int] = {}
    for v in pilot:
        by_line[v["published_line_name"]] = by_line.get(v["published_line_name"], 0) + 1
    breakdown = ", ".join(
        f"{l}:{by_line.get(l, 0)}" for l in PILOT_LINES
    ) or "none"
    log.info(
        "  BODS TFLO fetch → %d total vehicles → %d pilot matches (%s)",
        len(parsed), len(rows), breakdown,
    )
    return len(rows)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true",
                        help="Run a single poll cycle and exit (best for demo)")
    parser.add_argument("--skip-topology", action="store_true",
                        help="Skip TfL topology bootstrap (if already cached)")
    args = parser.parse_args()

    log.info("DATA_DIR = %s", DATA_DIR)
    log.info("DB_PATH  = %s", DB_PATH)
    conn = open_db()
    try:
        if not args.skip_topology:
            bootstrap_topology(conn)

        if args.once:
            poll_all_pilot_lines(conn)
            return 0

        while True:
            try:
                poll_all_pilot_lines(conn)
            except Exception:
                log.exception("poll cycle failed — will retry next cycle")
            log.info("Sleeping %ds ...", BODS_POLL_INTERVAL)
            time.sleep(BODS_POLL_INTERVAL)
    except KeyboardInterrupt:
        log.info("Interrupted — closing DB.")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())