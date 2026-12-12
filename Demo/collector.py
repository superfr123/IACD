"""
collector.py — Minimum ingestion worker for IACD London Bus (PL1).

Role in the architecture (README §3 Mermaid):
    External APIs ──► [THIS COLLECTOR] ──► SQLite + data/raw/

What it does, in order:
    1. Bootstraps STATIC TfL topology once per run for pilot lines 38/73/158
       (outbound + inbound) via `/Line/{id}/Route/Sequence/{direction}`.
    2. Polls BODS SIRI-VM `/datafeed/?operatorRef=TFLO` (ALL London buses)
       every BODS_POLL_INTERVAL_S seconds (environment; default 25), then filters client-side to pilot lines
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
    • No delay computation (SIRI-VM `Delay` is null for TFLO — see report Q5).
      We persist the primitives needed by a PL2 worker.

The BODS API key comes from the BODS_API_KEY environment variable (never from the
code; see .env.example). In PowerShell: $env:BODS_API_KEY = "<key>"

Usage:
    python collector.py --once              # one-shot snapshot (best for a demo)
    python collector.py                     # continuous polling loop (Ctrl+C to stop)
    python collector.py --raw gzip          # continuous, raw BODS XML gzipped (~10x smaller)
    python collector.py --backfill-raw      # fill trip/origin fields from archived raw XML

Storage location: set IACD_DATA_DIR to write the DB and raw archive outside
the repository (see contract.py).
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import sqlite3
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import requests
try:
    import polyline
except ImportError:
    polyline = None

try:
    import storage
    from contract import (DATA_DIR, DB_PATH, DIRECTION_REF_TO_TFL, RAW_DIR, env_seconds,
                          tfl_direction)
except ModuleNotFoundError:  # imported as Demo.collector from the repository root
    from Demo import storage
    from Demo.contract import (DATA_DIR, DB_PATH, DIRECTION_REF_TO_TFL, RAW_DIR, env_seconds,
                               tfl_direction)

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
BODS_BASE_URL = "https://data.bus-data.dft.gov.uk/api/v1/"
BODS_API_KEY  = os.getenv("BODS_API_KEY", "")   # required for polling; no default in code
BODS_HEADERS  = {
    "Authorization": f"Token {BODS_API_KEY}",
    "Cache-Control": "no-cache",   # README §8: rule out cached responses
}
TFL_BASE_URL  = "https://api.tfl.gov.uk/"
TFL_HEADERS   = {"User-Agent": "IACD-LondonBus-Collector/1.0"}

TFL_OPERATOR_REF   = "TFLO"
PILOT_LINES        = ["38", "73", "158"]        # PUBLIC route numbers
PILOT_DIRECTIONS   = ["outbound", "inbound"]
BODS_POLL_INTERVAL = 25  # seconds — inside the validated 20–30 s window
# BODS_POLL_INTERVAL_S in the environment overrides it (NFR-02). BODS asks consumers for
# at most one request every 5 s, and two collectors may share one key: never below 10 s.
BODS_MIN_INTERVAL_S = 10
RAW_MODES          = ("full", "gzip", "none")
SQLITE_TIMEOUT_S   = 30  # collector, matcher and API may use the DB at once

SIRI_NS = {"siri": "http://www.siri.org.uk/siri"}

# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------
logging.Formatter.converter = time.gmtime   # timestamps below are labelled "Z"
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

def _extract_coord_pairs(obj) -> list[tuple[float, float]]:
    """Recursively extract [lon, lat] pairs from arbitrarily nested lists."""
    pairs: list[tuple[float, float]] = []

    def walk(x) -> bool:
        if not isinstance(x, (list, tuple)):
            return False
        if len(x) == 2 and all(isinstance(v, (int, float)) for v in x):
            pairs.append((float(x[0]), float(x[1])))  # (lon, lat)
            return True
        for item in x:
            if not walk(item):
                return False
        return True

    if not walk(obj):
        return []
    return pairs


def _parse_tfl_linestring(s, branch_idx: int = 0) -> list[tuple[float, float]]:
    """Return [(lat, lon), ...] from a TfL `lineStrings` entry.

    Supports two observed formats:
    - JSON-encoded nested array (current API): '[[[-0.055795,51.556792],...]]'
    - Google-encoded polyline string (legacy / different endpoints)
    """
    if not s:
        return []

    if isinstance(s, str):
        stripped = s.lstrip()
        if stripped.startswith('['):
            try:
                parsed = json.loads(s)
            except (ValueError, TypeError):
                return []
        else:
            # Legacy Google-encoded polyline fallback
            if polyline is not None:
                for prec in (6, 5):
                    try:
                        pts = polyline.decode(s, precision=prec)
                    except Exception:
                        continue
                    if pts and 51.0 <= pts[0][0] <= 52.0 and -1.0 <= pts[0][1] <= 1.0:
                        return pts
            return []
    else:
        parsed = s

    # If parsed is a MultiLineString (list of lines), select the target branch
    # rather than flattening all alternative paths together (which creates
    # backward leaps and non-monotonic arc positions).
    if isinstance(parsed, list) and len(parsed) > 0 and isinstance(parsed[0], list):
        if len(parsed[0]) > 0 and isinstance(parsed[0][0], list):
            target = parsed[branch_idx] if branch_idx < len(parsed) else parsed[0]
        else:
            target = parsed
    else:
        target = parsed

    pairs = _extract_coord_pairs(target)
    coords: list[tuple[float, float]] = []
    for lon, lat in pairs:
        if not (51.0 <= lat <= 52.0 and -1.0 <= lon <= 1.0):
            return []   # out-of-London → wrong format, bail out entirely
        coords.append((lat, lon))
    return coords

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
    raw_payload_id      INTEGER REFERENCES raw_payloads(id),
    direction              TEXT,            -- TfL vocabulary ('outbound' | 'inbound'), from contract.tfl_direction
    vehicle_journey_ref    TEXT,            -- BODS VehicleJourneyRef (trip id)
    origin_ref             TEXT,            -- ATCO code of the trip's first stop
    destination_ref        TEXT,            -- ATCO code of the trip's last stop
    origin_aimed_departure TEXT             -- scheduled departure from origin (timetable)
);

CREATE INDEX IF NOT EXISTS idx_veh_line_fetched
    ON vehicle_observations(line_ref, fetched_at);
CREATE INDEX IF NOT EXISTS idx_veh_vehicle
    ON vehicle_observations(vehicle_ref);
CREATE INDEX IF NOT EXISTS idx_veh_vehicle_recorded
    ON vehicle_observations(vehicle_ref, recorded_at);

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

CREATE TABLE IF NOT EXISTS route_geometry (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    line_ref      TEXT    NOT NULL,
    direction     TEXT    NOT NULL,
    branch_index  INTEGER NOT NULL,
    vertex_order  INTEGER NOT NULL,
    latitude      REAL    NOT NULL,
    longitude     REAL    NOT NULL,
    fetched_at    TEXT    NOT NULL,
    UNIQUE(line_ref, direction, branch_index, vertex_order)
);

CREATE INDEX IF NOT EXISTS idx_geom_line_dir_branch
    ON route_geometry(line_ref, direction, branch_index, vertex_order);

CREATE INDEX IF NOT EXISTS idx_stops_line_dir
    ON route_stops(line_ref, direction, branch_index, sequence_order);
"""


# Columns added after the first version of vehicle_observations. Databases
# created before them (e.g. the one committed by the API work) are upgraded
# in place by _migrate(); nothing is dropped or rewritten.
VEHICLE_OBS_ADDED_COLUMNS = {
    "direction":              "TEXT",
    "vehicle_journey_ref":    "TEXT",
    "origin_ref":             "TEXT",
    "destination_ref":        "TEXT",
    "origin_aimed_departure": "TEXT",
}


def _migrate(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(vehicle_observations)")}
    for name, sql_type in VEHICLE_OBS_ADDED_COLUMNS.items():
        if name not in cols:
            conn.execute(f"ALTER TABLE vehicle_observations ADD COLUMN {name} {sql_type}")
    # Rows ingested before the `direction` column existed get it from direction_ref.
    for ref, tfl in DIRECTION_REF_TO_TFL.items():
        conn.execute(
            "UPDATE vehicle_observations SET direction = ? "
            " WHERE direction IS NULL AND direction_ref = ?",
            (tfl, ref),
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_veh_journey "
        "    ON vehicle_observations(vehicle_journey_ref)"
    )


def open_db(db_path: Optional[Path] = None):
    if db_path is None and storage.postgres_enabled():
        return storage.connect_postgres()
    db_path = Path(db_path) if db_path else DB_PATH
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=SQLITE_TIMEOUT_S)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()
    return conn


def _persist_raw(filename: str, content: bytes, mode: str = "full") -> Optional[Path]:
    """Archive a raw payload. mode: 'full' (as is), 'gzip' (.gz), 'none' (skip)."""
    if mode == "none":
        return None
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    if mode == "gzip":
        path = RAW_DIR / (filename + ".gz")
        path.write_bytes(gzip.compress(content, compresslevel=6))
    else:
        path = RAW_DIR / filename
        path.write_bytes(content)
    return path


def prune_raw_archive(days: float, now: Optional[float] = None) -> int:
    """Remove only expired BODS/Countdown raw files, never DB rows or topology."""
    if days <= 0 or not RAW_DIR.is_dir():
        return 0
    cutoff = (time.time() if now is None else now) - days * 86400
    removed = 0
    for path in RAW_DIR.iterdir():
        name = path.name
        known = (name.startswith("bods_tflo_") and name.endswith((".xml", ".xml.gz"))
                 or name.startswith("tfl_arrivals_") and name.endswith((".json", ".json.gz")))
        if not known or path.is_symlink():
            continue
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except FileNotFoundError:
            pass
        except OSError as e:
            log.warning("Raw cleanup failed for %s: %s", path.name, e)
    return removed


def retry_interval(interval: float, failures: int) -> float:
    """Normal cadence on success; exponential backoff capped at 300 s (or base)."""
    return max(interval, min(300.0, interval * 2 ** min(failures, 8)))


def _read_raw(path: Path) -> bytes:
    data = path.read_bytes()
    return gzip.decompress(data) if path.suffix == ".gz" else data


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


def store_route_sequence(conn, line_ref, direction, data, fetched_at) -> tuple[int, int]:
    """Upsert stops + decode & store polyline geometry.

    TfL's Route/Sequence payload structure (observed 2026-10-29):
      - Per-sequence:  stopPointSequences[i].stopPoint  (ordered stops)
      - Top-level:     lineStrings  = list[str], each string is a JSON array
                       of [lon, lat] pairs (GeoJSON order).
    Per-sequence `lineString` does NOT exist for this endpoint — the analysis
    doc's mention of it was either aspirational or referred to an older API.
    """
    sequences = data.get("stopPointSequences") or []
    top_linestrings = data.get("lineStrings") or []
    n_seqs = len(sequences)
    n_stops = 0
    n_vertices = 0

    for branch_idx, seq in enumerate(sequences):
        branch_stops = seq.get("stopPoint") or []

        # ---- Stops ----
        # TfL does change routes (e.g. route 38 went from 44 to 30 outbound
        # stops between Oct and Dec 2026). Upserting alone would leave the old
        # tail stops in place, so drop rows beyond the new sequence first.
        if branch_stops:
            conn.execute(
                "DELETE FROM route_stops "
                " WHERE line_ref=? AND direction=? AND branch_index=? AND sequence_order >= ?",
                (line_ref, direction, branch_idx, len(branch_stops)),
            )
        for order, stop in enumerate(branch_stops):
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
            n_stops += 1

        # ---- Geometry ----
        conn.execute(
            "DELETE FROM route_geometry "
            " WHERE line_ref=? AND direction=? AND branch_index=?",
            (line_ref, direction, branch_idx),
        )

        # Candidate polylines for this branch, in priority order, each with the
        # part to take if the string holds several alternative paths:
        #   1. per-sequence lineString  (older API format, if present) -> part 0
        #   2. lineStrings[branch_idx]  (aligned 1:1 with stopPointSequences) -> part 0
        #   3. lineStrings[0]           (single aggregate, shared across branches)
        #                                -> part branch_idx
        candidates: list[tuple[str, int]] = []
        if seq.get("lineString"):
            candidates.append((seq["lineString"], 0))
        if top_linestrings:
            if n_seqs == len(top_linestrings) and branch_idx < len(top_linestrings):
                candidates.append((top_linestrings[branch_idx], 0))
            candidates.append((top_linestrings[0], branch_idx))

        vertices: list[tuple[float, float]] = []
        for cand, part_idx in candidates:
            if cand:
                vertices = _parse_tfl_linestring(cand, branch_idx=part_idx)
                if vertices:
                    break

        for v_order, (vlat, vlon) in enumerate(vertices):
            conn.execute(
                """INSERT INTO route_geometry
                       (line_ref, direction, branch_index, vertex_order,
                        latitude, longitude, fetched_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (line_ref, direction, branch_idx, v_order,
                 vlat, vlon, fetched_at),
            )
            n_vertices += 1

    # Branches TfL no longer returns. Guarded so an empty or failed payload
    # never wipes the stored topology.
    if n_seqs:
        for table in ("route_stops", "route_geometry"):
            conn.execute(
                f"DELETE FROM {table} WHERE line_ref=? AND direction=? AND branch_index >= ?",
                (line_ref, direction, n_seqs),
            )

    conn.commit()
    return n_stops, n_vertices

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
            n_stops, n_vertices = store_route_sequence(conn, line, direction, data, fetched_at)
            log.info("  topology %-4s %-8s → %3d stops, %3d polyline vertices",
                    line, direction, n_stops, n_vertices)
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
    """Parse SIRI-VM into flat dicts. `Delay` deliberately not extracted (always null for TFLO).

    Trip fields observed in TFLO payloads (2026-10-30, ~99.7% of records):
    VehicleJourneyRef, OriginRef, DestinationRef, OriginAimedDepartureTime.
    """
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

        journey_ref = (
            mvj.findtext("siri:VehicleJourneyRef", None, SIRI_NS)
            # standard SIRI location, in case BODS switches to it
            or mvj.findtext("siri:FramedVehicleJourneyRef/siri:DatedVehicleJourneyRef", None, SIRI_NS)
        )
        direction_ref = mvj.findtext("siri:DirectionRef", None, SIRI_NS)
        out.append({
            "recorded_at":            activity.findtext("siri:RecordedAtTime", None, SIRI_NS),
            "line_ref":               mvj.findtext("siri:LineRef", None, SIRI_NS),
            "published_line_name":    mvj.findtext("siri:PublishedLineName", None, SIRI_NS),
            "vehicle_ref":            mvj.findtext("siri:VehicleRef", None, SIRI_NS),
            "operator_ref":           mvj.findtext("siri:OperatorRef", None, SIRI_NS),
            "direction_ref":          direction_ref,
            "direction":              tfl_direction(direction_ref),
            "destination_name":       mvj.findtext("siri:DestinationName", None, SIRI_NS),
            "bearing":                _to_float(mvj.findtext("siri:Bearing", None, SIRI_NS)),
            "latitude":               lat,
            "longitude":              lon,
            "vehicle_journey_ref":    journey_ref,
            "origin_ref":             mvj.findtext("siri:OriginRef", None, SIRI_NS),
            "destination_ref":        mvj.findtext("siri:DestinationRef", None, SIRI_NS),
            "origin_aimed_departure": mvj.findtext("siri:OriginAimedDepartureTime", None, SIRI_NS),
        })
    return out


def poll_all_pilot_lines(conn, raw_mode: str = "full") -> Optional[int]:
    """One whole-TFLO fetch; None means fetch failure, 0 is a valid empty result."""
    fetched_at = _utc_iso()
    xml_bytes = fetch_all_tflo()
    if xml_bytes is None:
        return None

    path = _persist_raw(f"bods_tflo_{_utc_compact()}.xml", xml_bytes, raw_mode)
    raw_id = storage.insert_id(conn,
        """INSERT INTO raw_payloads
               (source, line_ref, direction, fetched_at,
                file_path, byte_size, content_type)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        # file_path '' = payload not archived (--raw none); byte_size = uncompressed size
        ("bods", None, None, fetched_at, str(path) if path else "",
         len(xml_bytes), "application/xml"),
    )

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
            v["direction"],
            v["vehicle_journey_ref"],
            v["origin_ref"],
            v["destination_ref"],
            v["origin_aimed_departure"],
        )
        for v in pilot
    ]
    if rows:
        conn.executemany(
            """INSERT INTO vehicle_observations
                   (fetched_at, recorded_at, line_ref, published_line_name,
                    vehicle_ref, operator_ref, direction_ref, destination_name,
                    bearing, latitude, longitude, raw_payload_id,
                    direction, vehicle_journey_ref, origin_ref, destination_ref,
                    origin_aimed_departure)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
# Backfill trip fields from the raw archive (no network)
# --------------------------------------------------------------------------
def _resolve_raw_path(file_path: str) -> Optional[Path]:
    """Stored paths are absolute and machine-specific; fall back to RAW_DIR/<name>."""
    if not file_path:
        return None
    p = Path(file_path)
    if p.exists():
        return p
    local = RAW_DIR / p.name
    return local if local.exists() else None


def backfill_from_raw(conn) -> dict:
    """Fill direction / trip / origin fields of existing rows from archived BODS XML.

    Rows are matched on (raw_payload_id, vehicle_ref, recorded_at), so only the
    observations that actually came from each archived payload are touched.
    """
    stats = {"payloads": 0, "missing_files": 0, "rows_updated": 0}
    payloads = conn.execute(
        "SELECT id, file_path FROM raw_payloads WHERE source = 'bods' ORDER BY id"
    ).fetchall()
    for p in payloads:
        stats["payloads"] += 1
        path = _resolve_raw_path(p["file_path"])
        if path is None:
            stats["missing_files"] += 1
            continue
        vehicles = parse_bods_vehicles(_read_raw(path))
        params = [
            (v["direction"], v["vehicle_journey_ref"], v["origin_ref"],
             v["destination_ref"], v["origin_aimed_departure"],
             p["id"], v["vehicle_ref"], v["recorded_at"])
            for v in vehicles if v.get("published_line_name") in PILOT_LINES
        ]
        cur = conn.executemany(
            """UPDATE vehicle_observations
                  SET direction              = COALESCE(?, direction),
                      vehicle_journey_ref    = ?,
                      origin_ref             = ?,
                      destination_ref        = ?,
                      origin_aimed_departure = ?
                WHERE raw_payload_id = ? AND vehicle_ref = ? AND recorded_at = ?""",
            params,
        )
        stats["rows_updated"] += max(0, cur.rowcount)
    conn.commit()
    return stats


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true",
                        help="Run a single poll cycle and exit (best for demo)")
    parser.add_argument("--skip-topology", action="store_true",
                        help="Skip TfL topology bootstrap (if already cached)")
    parser.add_argument("--raw", choices=RAW_MODES, default="full",
                        help="Raw BODS archive: full XML (default), gzip (~10x smaller) or none")
    parser.add_argument("--backfill-raw", action="store_true",
                        help="Fill trip/origin fields of existing rows from the raw archive, then exit")
    args = parser.parse_args()

    if not BODS_API_KEY and not args.backfill_raw:
        log.error("BODS_API_KEY is not set. Set the environment variable "
                  "(PowerShell: $env:BODS_API_KEY = \"<key>\"; Docker: .env).")
        return 2
    try:
        interval = env_seconds("BODS_POLL_INTERVAL_S", BODS_POLL_INTERVAL, BODS_MIN_INTERVAL_S)
        retention_days = env_seconds("RAW_RETENTION_DAYS", 0, 0)
    except ValueError as e:
        log.error("%s", e)
        return 2

    log.info("DATA_DIR = %s", DATA_DIR)
    log.info("Database = %s", "PostgreSQL" if storage.postgres_enabled() else DB_PATH)
    conn = open_db()
    try:
        if args.backfill_raw:
            stats = backfill_from_raw(conn)
            log.info("Backfill from raw archive: %s", stats)
            return 0

        if not args.skip_topology:
            bootstrap_topology(conn)

        if args.once:
            poll_all_pilot_lines(conn, args.raw)
            return 0

        log.info("Continuous polling every %gs (raw archive: %s). Ctrl+C to stop.",
                 interval, args.raw)
        failures = 0
        next_cleanup = 0.0
        while True:
            started = time.monotonic()
            if retention_days and started >= next_cleanup:
                try:
                    removed = prune_raw_archive(retention_days)
                    log.info("Raw cleanup: %d expired files removed", removed)
                except OSError:
                    log.exception("Raw cleanup failed; collection continues")
                next_cleanup = started + 3600
            try:
                if conn is None:
                    conn = open_db()
                stored = poll_all_pilot_lines(conn, args.raw)
                failures = failures + 1 if stored is None else 0
            except Exception:
                log.exception("poll cycle failed — will retry next cycle")
                conn = storage.recover_connection(conn)
                failures += 1
            delay = retry_interval(interval, failures)
            if failures:
                log.warning("BODS backoff: next cycle in up to %gs", delay)
            time.sleep(max(0.0, delay - (time.monotonic() - started)))
    except KeyboardInterrupt:
        log.info("Interrupted — closing DB.")
        return 0
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    sys.exit(main())