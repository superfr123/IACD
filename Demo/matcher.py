"""
matcher.py — Spatial route matcher for IACD London Bus (task T06).

Role in the architecture (README §3):
    vehicle_observations ──┐
                           ├──► [THIS MATCHER] ──► position of the bus on its own route
    route_stops / geometry ┘

For each observation it finds the branch of the bus's own direction and computes:
    • seg_from / seg_to   stops before and after the bus (seg_to = next stop)
    • seg_t               progress between them, t ∈ [0, 1]
    • route_arc_m         distance along the branch from its first stop, in metres
    • dist_m              distance from the road; off_route if > OFF_ROUTE_THRESHOLD_M
    • nearest_stop        closest stop on that branch (display only, README Pitfall 7)

Direction rule (`direction_source` in the output):
    direction_ref   BODS DirectionRef / `direction` column, via contract.tfl_direction
    bearing         direction unknown: a branch within OFF_ROUTE_THRESHOLD_M whose road
                    heading is within HEADING_TOLERANCE_DEG of the bus bearing
    all             neither worked: nearest branch of any direction

Positions along a branch use the TfL road shape (`route_geometry`). Each stop's
position on the shape is computed once per branch (PreparedBranch). Branches without
a shape, or whose stops do not project in order, use straight lines between stops.

Coordinate system: WGS84 (EPSG:4326) decimal degrees ONLY.

Modes:
    # Live (default): latest collection cycle; positions older than 300 s are dropped
    python Demo/matcher.py --line 38
    # Historical: every distinct report (vehicle_ref, recorded_at) → table vehicle_matches
    python Demo/matcher.py --historical [--since 2026-12-06T18:00] [--until ...]
    # Sample JSON files (the "sample JSON" of the PL1 spec)
    python Demo/matcher.py --stops-json Demo/samples/route_38_stops.json \
                           --vehicles-json Demo/samples/vehicles_38_latest.json
    python Demo/matcher.py --export-samples --line 38 --out-dir Demo/samples
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import sqlite3
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

try:
    import storage
    from contract import DB_PATH, LIVE_MAX_STALENESS_S, parse_utc, staleness_s, tfl_direction
except ModuleNotFoundError:  # imported as Demo.matcher from the repository root
    from Demo import storage
    from Demo.contract import DB_PATH, LIVE_MAX_STALENESS_S, parse_utc, staleness_s, tfl_direction

# Ensure Windows terminals handle unicode arrows (→) and dashes (—) gracefully
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Stored with every row of vehicle_matches. Change it when matching logic changes,
# so --historical re-matches old rows and T07 can tell results apart.
MATCHER_VERSION = "t06.1"

OFF_ROUTE_THRESHOLD_M = 100.0
HEADING_TOLERANCE_DEG = 90.0
EARTH_RADIUS_M        = 6_371_000.0
SQLITE_TIMEOUT_S      = 30      # the collector writes to the same database
HISTORICAL_BATCH      = 500     # observations per read/write batch


# --------------------------------------------------------------------------
# Geo helpers
# --------------------------------------------------------------------------
def haversine_m(lat1, lon1, lat2, lon2) -> float:
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (math.sin(dphi / 2) ** 2
         + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2)
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


def point_to_segment_m(p, a, b):
    """Distance from point p to segment (a→b) in metres, plus along-segment t.

    Uses a local equirectangular projection centred near the segment. Planar
    error over a <1 km bus segment is sub-metre.
    """
    lat0 = math.radians((a[0] + b[0] + p[0]) / 3.0)

    def to_xy(pt):
        x = math.radians(pt[1] - a[1]) * EARTH_RADIUS_M * math.cos(lat0)
        y = math.radians(pt[0] - a[0]) * EARTH_RADIUS_M
        return x, y

    px, py = to_xy(p)
    bx, by = to_xy(b)
    seg_len_sq = bx * bx + by * by
    if seg_len_sq == 0.0:
        return math.hypot(px, py), 0.0
    t = max(0.0, min(1.0, (px * bx + py * by) / seg_len_sq))
    return math.hypot(px - t * bx, py - t * by), t


def initial_bearing_deg(lat1, lon1, lat2, lon2) -> float:
    """Compass heading from point 1 to point 2, degrees clockwise from north."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dlam = math.radians(lon2 - lon1)
    x = math.sin(dlam) * math.cos(phi2)
    y = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlam)
    return math.degrees(math.atan2(x, y)) % 360.0


def heading_diff_deg(a: float, b: float) -> float:
    """Smallest angle between two compass headings, 0–180°."""
    return abs((a - b + 180.0) % 360.0 - 180.0)


def _cumulative_arc_lengths(polyline: list[tuple[float, float]]) -> list[float]:
    """Cumulative arc length (metres) at each polyline vertex."""
    cum = [0.0]
    for i in range(len(polyline) - 1):
        cum.append(cum[-1] + haversine_m(
            polyline[i][0], polyline[i][1],
            polyline[i+1][0], polyline[i+1][1],
        ))
    return cum


def _project_point_to_polyline(p, polyline, cum):
    """Return (distance_m, arc_length_m, vertex_idx, t_in_segment)."""
    best = (float("inf"), 0.0, 0, 0.0)
    for i in range(len(polyline) - 1):
        d, t = point_to_segment_m(p, polyline[i], polyline[i+1])
        if d < best[0]:
            seg_len = cum[i+1] - cum[i]
            best = (d, cum[i] + t * seg_len, i, t)
    return best


def _stop_arc_positions(stops, polyline, cum):
    """Project each stop onto the polyline → its cumulative arc position."""
    return [
        _project_point_to_polyline((s.lat, s.lon), polyline, cum)[1]
        for s in stops
    ]


# --------------------------------------------------------------------------
# Data classes
# --------------------------------------------------------------------------
@dataclass
class Stop:
    branch_index:   int
    sequence_order: int
    atco_code:      Optional[str]
    name:           Optional[str]
    lat:            float
    lon:            float


@dataclass
class Vehicle:
    vehicle_ref: Optional[str]
    line_ref:    Optional[str]
    direction:   Optional[str]   # as reported: BODS '1'/'2' or TfL 'outbound'/'inbound'
    recorded_at: Optional[str]
    lat:         float
    lon:         float
    bearing:             Optional[float] = None
    fetched_at:          Optional[str]   = None
    observation_id:      Optional[int]   = None
    vehicle_journey_ref: Optional[str]   = None


@dataclass
class PreparedBranch:
    """One stop sequence of one direction, with everything matching needs precomputed."""
    line_ref:     str
    direction:    str
    branch_index: int
    stops:        list[Stop]
    polyline:     list[tuple[float, float]]
    cum:            list[float] = field(default_factory=list)  # polyline arc length per vertex
    seg_headings:   list[float] = field(default_factory=list)  # heading of each polyline segment
    stop_arcs:      list[float] = field(default_factory=list)  # each stop's arc position on the polyline
    stop_arcs_increasing: bool = False
    chord_cum:      list[float] = field(default_factory=list)  # straight-line distance from first stop
    chord_headings: list[float] = field(default_factory=list)  # heading of each stop-to-stop line

    @property
    def uses_road(self) -> bool:
        """True when positions come from the road shape, False for straight lines."""
        return self.stop_arcs_increasing

    @property
    def arc_source(self) -> str:
        return "road" if self.uses_road else "stops"

    @property
    def stop_positions_m(self) -> list[float]:
        """Each stop's distance from the first stop, on the same scale as route_arc_m."""
        if self.uses_road:
            return [a - self.stop_arcs[0] for a in self.stop_arcs]
        return list(self.chord_cum)


def prepare_branch(line_ref, direction, branch_index, stops, polyline=None) -> PreparedBranch:
    stops = sorted(stops, key=lambda s: s.sequence_order)
    b = PreparedBranch(str(line_ref), direction, int(branch_index), stops, list(polyline or []))

    b.chord_cum = [0.0]
    for s, e in zip(stops, stops[1:]):
        b.chord_cum.append(b.chord_cum[-1] + haversine_m(s.lat, s.lon, e.lat, e.lon))
        b.chord_headings.append(initial_bearing_deg(s.lat, s.lon, e.lat, e.lon))

    if len(b.polyline) >= 2 and len(stops) >= 2:
        cum = _cumulative_arc_lengths(b.polyline)
        if cum[-1] > 0:
            b.cum = cum
            b.seg_headings = [initial_bearing_deg(p[0], p[1], q[0], q[1])
                              for p, q in zip(b.polyline, b.polyline[1:])]
            b.stop_arcs = _stop_arc_positions(stops, b.polyline, cum)
            # Out-of-order positions mean a stop snapped to the wrong part of the
            # shape (or the shape runs the other way): use straight lines instead.
            b.stop_arcs_increasing = all(x <= y for x, y in zip(b.stop_arcs, b.stop_arcs[1:]))
    return b


@dataclass
class BranchMatch:
    branch:       PreparedBranch
    seg_index:    int
    seg_t:        float
    dist_m:       float
    route_arc_m:  float
    road_heading: float


def match_on_branch(p: tuple[float, float], branch: PreparedBranch) -> Optional[BranchMatch]:
    """Position of point p (lat, lon) on one branch."""
    stops = branch.stops
    if len(stops) < 2:
        return None

    if branch.uses_road:
        d, arc, vi, _ = _project_point_to_polyline(p, branch.polyline, branch.cum)
        arcs = branch.stop_arcs
        i = min(max(bisect.bisect_right(arcs, arc) - 1, 0), len(arcs) - 2)
        seg_len = arcs[i + 1] - arcs[i]
        t = 0.0 if seg_len <= 0.0 else min(1.0, max(0.0, (arc - arcs[i]) / seg_len))
        return BranchMatch(branch, i, t, d, arc - arcs[0], branch.seg_headings[vi])

    best = None
    for i, (s, e) in enumerate(zip(stops, stops[1:])):
        d, t = point_to_segment_m(p, (s.lat, s.lon), (e.lat, e.lon))
        if best is None or d < best[0]:
            best = (d, i, t)
    d, i, t = best
    seg_len = branch.chord_cum[i + 1] - branch.chord_cum[i]
    return BranchMatch(branch, i, t, d, branch.chord_cum[i] + t * seg_len,
                       branch.chord_headings[i])


@dataclass
class MatchResult:
    vehicle:               Vehicle
    branch:                PreparedBranch
    seg_index:             int
    seg_t:                 float
    seg_distance:          float
    route_arc_m:           float
    direction_source:      str
    heading_diff_deg:      Optional[float]
    nearest_stop:          Stop
    nearest_stop_distance: float

    @property
    def direction(self) -> str:
        return self.branch.direction

    @property
    def seg_from(self) -> Stop:
        return self.branch.stops[self.seg_index]

    @property
    def seg_to(self) -> Stop:
        return self.branch.stops[self.seg_index + 1]

    @property
    def off_route(self) -> bool:
        return self.seg_distance > OFF_ROUTE_THRESHOLD_M

    def to_dict(self) -> dict:
        v = self.vehicle
        return {
            "vehicle_ref":      v.vehicle_ref,
            "line_ref":         v.line_ref,
            "direction":        self.direction,
            "reported_direction": v.direction,
            "direction_source": self.direction_source,
            "branch_index":     self.branch.branch_index,
            "recorded_at":      v.recorded_at,
            "latitude":         v.lat,
            "longitude":        v.lon,
            "bearing":          v.bearing,
            "heading_diff_deg": (None if self.heading_diff_deg is None
                                 else round(self.heading_diff_deg, 1)),
            "route_arc_m":      round(self.route_arc_m, 1),
            "arc_source":       self.branch.arc_source,
            "nearest_stop": {
                "atco_code":  self.nearest_stop.atco_code,
                "stop_name":  self.nearest_stop.name,
                "distance_m": round(self.nearest_stop_distance, 1),
            },
            "nearest_segment": {
                "index":      self.seg_index,
                "from_atco":  self.seg_from.atco_code,
                "from_name":  self.seg_from.name,
                "to_atco":    self.seg_to.atco_code,
                "to_name":    self.seg_to.name,
                "distance_m": round(self.seg_distance, 1),
                "t":          round(self.seg_t, 3),
            },
            "off_route_flag": self.off_route,
        }

    def to_row(self, matched_at: str) -> tuple:
        """Values for VEHICLE_MATCH_COLUMNS."""
        v = self.vehicle
        return (
            v.observation_id, v.vehicle_ref, v.line_ref, self.direction,
            self.branch.branch_index, v.vehicle_journey_ref, v.recorded_at,
            self.seg_from.atco_code, self.seg_to.atco_code, self.seg_index, self.seg_t,
            self.route_arc_m, self.branch.arc_source, self.seg_distance, int(self.off_route),
            self.direction_source, self.heading_diff_deg, MATCHER_VERSION, matched_at,
        )


# --------------------------------------------------------------------------
# Core matching
# --------------------------------------------------------------------------
def _choose_branch(v: Vehicle, branches: list[PreparedBranch]) -> tuple[Optional[BranchMatch], str]:
    p = (v.lat, v.lon)

    wanted = tfl_direction(v.direction)
    if wanted:
        own = [m for m in (match_on_branch(p, b) for b in branches if b.direction == wanted) if m]
        if own:
            return min(own, key=lambda m: m.dist_m), "direction_ref"

    found = [m for m in (match_on_branch(p, b) for b in branches) if m]
    if not found:
        return None, "all"
    if v.bearing is not None:
        same_way = [m for m in found
                    if m.dist_m <= OFF_ROUTE_THRESHOLD_M
                    and heading_diff_deg(v.bearing, m.road_heading) <= HEADING_TOLERANCE_DEG]
        if same_way:
            return min(same_way, key=lambda m: m.dist_m), "bearing"
    return min(found, key=lambda m: m.dist_m), "all"


def match_vehicle(v: Vehicle, branches: list[PreparedBranch]) -> Optional[MatchResult]:
    """Match one vehicle against the branches of its line (both directions)."""
    m, source = _choose_branch(v, branches)
    if m is None:
        return None

    # Nearest stop, on the chosen branch only.
    best_stop, best_d = None, float("inf")
    for s in m.branch.stops:
        d = haversine_m(v.lat, v.lon, s.lat, s.lon)
        if d < best_d:
            best_d, best_stop = d, s

    return MatchResult(
        vehicle=v,
        branch=m.branch,
        seg_index=m.seg_index,
        seg_t=m.seg_t,
        seg_distance=m.dist_m,
        route_arc_m=m.route_arc_m,
        direction_source=source,
        heading_diff_deg=(None if v.bearing is None
                          else heading_diff_deg(v.bearing, m.road_heading)),
        nearest_stop=best_stop,
        nearest_stop_distance=best_d,
    )


class MatchStats:
    """Counts used in the live and historical summaries."""

    def __init__(self) -> None:
        self.matched = 0
        self.off_route = 0
        self.sources: Counter = Counter()
        self.heading_known = 0
        self.heading_ok = 0
        self.seconds = 0.0

    def add(self, r: MatchResult) -> None:
        self.matched += 1
        self.off_route += int(r.off_route)
        self.sources[r.direction_source] += 1
        if r.heading_diff_deg is not None:
            self.heading_known += 1
            self.heading_ok += int(r.heading_diff_deg <= HEADING_TOLERANCE_DEG)

    def merge(self, other: "MatchStats") -> None:
        self.matched += other.matched
        self.off_route += other.off_route
        self.sources.update(other.sources)
        self.heading_known += other.heading_known
        self.heading_ok += other.heading_ok
        self.seconds += other.seconds

    def summary(self) -> str:
        src = ", ".join(f"{k} {self.sources[k]}" for k in ("direction_ref", "bearing", "all")
                        if self.sources[k])
        ms = 1000.0 * self.seconds / self.matched if self.matched else 0.0
        return (f"{self.matched} matched | {self.off_route} off-route "
                f"(> {OFF_ROUTE_THRESHOLD_M:.0f} m) | direction source: {src or '—'} | "
                f"heading within {HEADING_TOLERANCE_DEG:.0f}°: "
                f"{self.heading_ok}/{self.heading_known} | {ms:.2f} ms per bus")


def match_all(vehicles: Iterable[Vehicle], topology: dict[str, list[PreparedBranch]],
              stats: Optional[MatchStats] = None) -> list[MatchResult]:
    results = []
    t0 = time.perf_counter()
    for v in vehicles:
        r = match_vehicle(v, topology.get(str(v.line_ref), []))
        if r is not None:
            results.append(r)
            if stats is not None:
                stats.add(r)
    if stats is not None:
        stats.seconds += time.perf_counter() - t0
    return results


# --------------------------------------------------------------------------
# Topology loaders (DB and JSON share build_topology)
# --------------------------------------------------------------------------
def build_topology(stop_rows: Iterable, geometry_rows: Iterable = ()) -> dict[str, list[PreparedBranch]]:
    """Group stop and shape rows into PreparedBranch objects, per line.

    Rows are mappings with line_ref, direction, branch_index and lat/lon, plus
    sequence_order, atco_code, stop_name (stops) or vertex_order (shape).
    """
    stops: dict[tuple, list[Stop]] = {}
    for r in stop_rows:
        if r["lat"] is None or r["lon"] is None:
            continue
        key = (str(r["line_ref"]), r["direction"] or "unknown", int(r["branch_index"] or 0))
        stops.setdefault(key, []).append(Stop(
            branch_index=key[2],
            sequence_order=int(r["sequence_order"]),
            atco_code=r["atco_code"],
            name=r["stop_name"],
            lat=float(r["lat"]),
            lon=float(r["lon"]),
        ))

    vertices: dict[tuple, list[tuple[int, float, float]]] = {}
    for r in geometry_rows:
        if r["lat"] is None or r["lon"] is None:
            continue
        key = (str(r["line_ref"]), r["direction"] or "unknown", int(r["branch_index"] or 0))
        vertices.setdefault(key, []).append((int(r["vertex_order"]), float(r["lat"]), float(r["lon"])))

    topology: dict[str, list[PreparedBranch]] = {}
    for key in sorted(stops):
        line_ref, direction, branch_index = key
        polyline = [(lat, lon) for _, lat, lon in sorted(vertices.get(key, []))]
        topology.setdefault(line_ref, []).append(
            prepare_branch(line_ref, direction, branch_index, stops[key], polyline))
    return topology


def _table_exists(conn, name: str) -> bool:
    if storage.is_postgres(conn):
        return conn.execute("SELECT to_regclass(?) IS NOT NULL", (f"public.{name}",)).fetchone()[0]
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _columns(conn, table: str) -> set[str]:
    if storage.is_postgres(conn):
        return {r[0] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = ?", (table,))}
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def load_topology_from_db(conn, lines: Optional[list[str]] = None,
                          use_geometry: bool = True) -> dict[str, list[PreparedBranch]]:
    where, params = "", []
    if lines:
        where = f"WHERE line_ref IN ({','.join('?' * len(lines))})"
        params = list(lines)
    stop_rows = conn.execute(
        f"""SELECT line_ref, direction, branch_index, sequence_order, atco_code, stop_name,
                   latitude AS lat, longitude AS lon
              FROM route_stops {where}""", params).fetchall()
    geometry_rows = []
    # Older databases (e.g. the one committed with Api_service) have no road shapes.
    if use_geometry and _table_exists(conn, "route_geometry"):
        geometry_rows = conn.execute(
            f"""SELECT line_ref, direction, branch_index, vertex_order,
                       latitude AS lat, longitude AS lon
                  FROM route_geometry {where}""", params).fetchall()
    return build_topology(stop_rows, geometry_rows)


def load_topology_from_json(path: Path, use_geometry: bool = True) -> dict[str, list[PreparedBranch]]:
    """Read a file written by --export-samples."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    line_ref = data.get("line_ref")

    def rows(items, fields):
        for item in items:
            row = {f: item.get(f) for f in fields}
            row["line_ref"] = item.get("line_ref", line_ref)
            yield row

    stop_rows = rows(data.get("stops", []), ("direction", "branch_index", "sequence_order",
                                             "atco_code", "stop_name", "lat", "lon"))
    geometry_rows = (rows(data.get("geometry", []),
                          ("direction", "branch_index", "vertex_order", "lat", "lon"))
                     if use_geometry else ())
    return build_topology(stop_rows, geometry_rows)


# --------------------------------------------------------------------------
# Vehicle loaders
# --------------------------------------------------------------------------
def _vehicle_select(conn) -> str:
    """SELECT for vehicle_observations that also works on databases from before T02."""
    cols = _columns(conn, "vehicle_observations")
    direction = "COALESCE(direction, direction_ref)" if "direction" in cols else "direction_ref"
    journey = "vehicle_journey_ref" if "vehicle_journey_ref" in cols else "NULL"
    return (f"SELECT id, fetched_at, recorded_at, vehicle_ref, line_ref, "
            f"{direction} AS direction, bearing, latitude AS lat, longitude AS lon, "
            f"{journey} AS vehicle_journey_ref FROM vehicle_observations")


def _vehicle_from_row(r) -> Optional[Vehicle]:
    if r["lat"] is None or r["lon"] is None:
        return None
    return Vehicle(
        vehicle_ref=r["vehicle_ref"],
        line_ref=r["line_ref"],
        direction=r["direction"],
        recorded_at=r["recorded_at"],
        lat=float(r["lat"]),
        lon=float(r["lon"]),
        bearing=None if r["bearing"] is None else float(r["bearing"]),
        fetched_at=r["fetched_at"],
        observation_id=r["id"],
        vehicle_journey_ref=r["vehicle_journey_ref"],
    )


def latest_cycle(conn) -> Optional[str]:
    """fetched_at of the most recent collection cycle (all lines)."""
    return conn.execute("SELECT MAX(fetched_at) FROM vehicle_observations").fetchone()[0]


def load_live_vehicles(conn, line_ref: str,
                       max_staleness_s: float = LIVE_MAX_STALENESS_S,
                       cycle: Optional[str] = None) -> tuple[list[Vehicle], int]:
    """Vehicles of one line in the latest cycle, without stale positions.

    Returns (fresh vehicles, number dropped as stale or without a timestamp).
    """
    cycle = cycle or latest_cycle(conn)
    if cycle is None:
        return [], 0
    rows = conn.execute(
        f"{_vehicle_select(conn)} WHERE line_ref = ? AND fetched_at = ? ORDER BY vehicle_ref",
        (str(line_ref), cycle)).fetchall()
    fresh, dropped = [], 0
    for r in rows:
        v = _vehicle_from_row(r)
        if v is None:
            continue
        s = staleness_s(r["fetched_at"], r["recorded_at"])
        if s is None or s > max_staleness_s:
            dropped += 1
            continue
        fresh.append(v)
    return fresh, dropped


def load_vehicles_from_json(path: Path) -> list[Vehicle]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return [
        Vehicle(
            vehicle_ref=v.get("vehicle_ref"),
            line_ref=v.get("line_ref", data.get("line_ref")),
            direction=v.get("direction") or v.get("direction_ref"),
            recorded_at=v.get("recorded_at"),
            lat=float(v["lat"]),
            lon=float(v["lon"]),
            bearing=None if v.get("bearing") is None else float(v["bearing"]),
            fetched_at=v.get("fetched_at"),
        )
        for v in data.get("vehicles", [])
        if v.get("lat") is not None and v.get("lon") is not None
    ]


# --------------------------------------------------------------------------
# Historical mode → vehicle_matches
# --------------------------------------------------------------------------
VEHICLE_MATCH_COLUMNS = (
    "observation_id", "vehicle_ref", "line_ref", "direction", "branch_index",
    "vehicle_journey_ref", "recorded_at", "seg_from_atco", "seg_to_atco", "seg_index",
    "seg_t", "route_arc_m", "arc_source", "dist_m", "off_route", "direction_source",
    "heading_diff_deg", "matcher_version", "matched_at",
)

VEHICLE_MATCHES_SCHEMA = """
CREATE TABLE IF NOT EXISTS vehicle_matches (
    observation_id      INTEGER PRIMARY KEY REFERENCES vehicle_observations(id),
    vehicle_ref         TEXT,
    line_ref            TEXT,
    direction           TEXT,       -- direction of the matched branch (TfL vocabulary)
    branch_index        INTEGER,
    vehicle_journey_ref TEXT,
    recorded_at         TEXT,       -- event time
    seg_from_atco       TEXT,
    seg_to_atco         TEXT,       -- next stop
    seg_index           INTEGER,    -- position of seg_from in the branch (0-based)
    seg_t               REAL,
    route_arc_m         REAL,       -- metres along the branch from its first stop
    arc_source          TEXT,       -- 'road' (TfL road shape) | 'stops' (straight lines)
    dist_m              REAL,       -- distance from the route
    off_route           INTEGER,
    direction_source    TEXT,       -- 'direction_ref' | 'bearing' | 'all'
    heading_diff_deg    REAL,       -- |bus bearing − road heading|, NULL without bearing
    matcher_version     TEXT,
    matched_at          TEXT
);
CREATE INDEX IF NOT EXISTS idx_matches_trip
    ON vehicle_matches(line_ref, vehicle_journey_ref, recorded_at);
CREATE INDEX IF NOT EXISTS idx_matches_vehicle
    ON vehicle_matches(vehicle_ref, recorded_at);
CREATE INDEX IF NOT EXISTS idx_matches_recorded
    ON vehicle_matches(recorded_at);           -- time windows (live worker, T17)
"""


def run_historical(conn, topology: dict[str, list[PreparedBranch]], lines: list[str],
                   since: Optional[str] = None, until: Optional[str] = None,
                   rematch: bool = False) -> dict:
    """Match every distinct report in [since, until) and write vehicle_matches.

    BODS re-sends a bus's last report in later cycles, so only the first row of
    each (vehicle_ref, recorded_at) is matched. Rows already matched by this
    MATCHER_VERSION are skipped unless rematch=True, so the command can be re-run
    while the collector keeps adding data.
    """
    if not storage.is_postgres(conn):
        conn.executescript(VEHICLE_MATCHES_SCHEMA)

    where = [f"line_ref IN ({','.join('?' * len(lines))})", "vehicle_ref IS NOT NULL",
             "recorded_at IS NOT NULL", "latitude IS NOT NULL", "longitude IS NOT NULL"]
    params: list = list(lines)
    # recorded_at is stored as 'YYYY-MM-DDTHH:MM:SS+00:00' (checked in both team
    # databases), so text comparison against the same format is time order.
    if since:
        where.append("recorded_at >= ?")
        params.append(since)
    if until:
        where.append("recorded_at < ?")
        params.append(until)
    cond = " AND ".join(where)

    rows_in_range = conn.execute(
        f"SELECT COUNT(*) FROM vehicle_observations WHERE {cond}", params).fetchone()[0]
    ids = [r[0] for r in conn.execute(
        f"SELECT MIN(id) FROM vehicle_observations WHERE {cond} "
        f"GROUP BY vehicle_ref, recorded_at ORDER BY 1", params)]
    reports = len(ids)
    if not rematch:
        # With a window, only the matches inside it can be among the ids (the live worker
        # calls this every few seconds and must not read every match ever made).
        done_sql = "SELECT observation_id FROM vehicle_matches WHERE matcher_version = ?"
        done_params: list = [MATCHER_VERSION]
        if since:
            done_sql += " AND recorded_at >= ?"
            done_params.append(since)
        if until:
            done_sql += " AND recorded_at < ?"
            done_params.append(until)
        done = {r[0] for r in conn.execute(done_sql, done_params)}
        ids = [i for i in ids if i not in done]

    stats = MatchStats()
    matched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    updates = ', '.join(f'{c} = excluded.{c}' for c in VEHICLE_MATCH_COLUMNS if c != 'observation_id')
    insert = (f"INSERT INTO vehicle_matches ({', '.join(VEHICLE_MATCH_COLUMNS)}) "
              f"VALUES ({', '.join('?' * len(VEHICLE_MATCH_COLUMNS))}) "
              f"ON CONFLICT(observation_id) DO UPDATE SET {updates}")
    select = _vehicle_select(conn)
    for start in range(0, len(ids), HISTORICAL_BATCH):
        chunk = ids[start:start + HISTORICAL_BATCH]
        rows = conn.execute(f"{select} WHERE id IN ({','.join('?' * len(chunk))})", chunk).fetchall()
        vehicles = [v for v in map(_vehicle_from_row, rows) if v is not None]
        results = match_all(vehicles, topology, stats)
        conn.executemany(insert, [r.to_row(matched_at) for r in results])
        conn.commit()   # short write transactions: the collector shares the file

    return {
        "rows_in_range": rows_in_range,
        "reports": reports,
        "repeats_removed": rows_in_range - reports,
        "already_matched": reports - len(ids),
        "to_match": len(ids),
        "unmatched": len(ids) - stats.matched,
        "stats": stats,
    }


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------
_SOURCE_SHORT = {"direction_ref": "ref", "bearing": "brg", "all": "all"}


def print_matches(results: list[MatchResult]) -> None:
    if not results:
        print("(no matches)")
        return
    header = (f"{'vehicle':<10} {'line':<4} {'dir':<3} {'src':<3} {'hdiff':>5} "
              f"{'lat':>9} {'lon':>10}  {'segment (from→to)':<25} {'t':>4} "
              f"{'arc_m':>7} {'d_seg':>6} {'nearest_stop':<11} {'d_stop':>7} {'off':>3}")
    print(header)
    print("-" * len(header))
    for r in results:
        seg = f"{r.seg_from.atco_code}→{r.seg_to.atco_code}"
        hdiff = "—" if r.heading_diff_deg is None else f"{r.heading_diff_deg:.0f}"
        print(f"{str(r.vehicle.vehicle_ref or '?'):<10} "
              f"{str(r.vehicle.line_ref or '?'):<4} "
              f"{r.direction[:3]:<3} {_SOURCE_SHORT.get(r.direction_source, '?'):<3} "
              f"{hdiff:>5} "
              f"{r.vehicle.lat:>9.5f} {r.vehicle.lon:>10.5f}  "
              f"{seg:<25} {r.seg_t:>4.2f} {r.route_arc_m:>7.0f} "
              f"{r.seg_distance:>5.1f}m "
              f"{str(r.nearest_stop.atco_code or '?'):<11} "
              f"{r.nearest_stop_distance:>6.1f}m "
              f"{'YES' if r.off_route else '':>3}")
    print("-" * len(header))


# --------------------------------------------------------------------------
# Export-samples mode: DB → sample JSON files (the "sample JSON" for the spec)
# --------------------------------------------------------------------------
def export_samples(conn, line_ref: str, out_dir: Path,
                   max_staleness_s: float = LIVE_MAX_STALENESS_S) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    stops = [
        dict(r) for r in conn.execute(
            """SELECT direction, branch_index, sequence_order, atco_code, stop_name,
                      latitude AS lat, longitude AS lon
                 FROM route_stops WHERE line_ref = ?
                ORDER BY direction, branch_index, sequence_order""", (line_ref,))
    ]
    geometry = [
        dict(r) for r in conn.execute(
            """SELECT direction, branch_index, vertex_order, latitude AS lat, longitude AS lon
                 FROM route_geometry WHERE line_ref = ?
                ORDER BY direction, branch_index, vertex_order""", (line_ref,))
    ] if _table_exists(conn, "route_geometry") else []

    payload = {"line_ref": line_ref, "coordinate_system": "WGS84 (EPSG:4326)", "stops": stops}
    if geometry:
        payload["geometry"] = geometry
    (out_dir / f"route_{line_ref}_stops.json").write_text(
        json.dumps(payload, indent=2), encoding="utf-8")
    print(f"Wrote {len(stops)} stops, {len(geometry)} polyline vertices "
          f"→ route_{line_ref}_stops.json")

    fresh, dropped = load_live_vehicles(conn, line_ref, max_staleness_s)
    vehicles = [
        {
            "vehicle_ref": v.vehicle_ref,
            "line_ref":    v.line_ref,
            "direction":   v.direction,
            "bearing":     v.bearing,
            "recorded_at": v.recorded_at,
            "fetched_at":  v.fetched_at,
            "lat":         v.lat,
            "lon":         v.lon,
        }
        for v in fresh
    ]
    (out_dir / f"vehicles_{line_ref}_latest.json").write_text(
        json.dumps({"line_ref": line_ref, "coordinate_system": "WGS84 (EPSG:4326)",
                    "vehicles": vehicles}, indent=2),
        encoding="utf-8")
    print(f"Wrote {len(vehicles)} vehicles ({dropped} stale dropped) "
          f"→ vehicles_{line_ref}_latest.json")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _connect(db_path: Path, readonly: bool) -> sqlite3.Connection:
    db_path = Path(db_path)
    if not db_path.exists():
        raise SystemExit(f"ERROR: database not found: {db_path}")
    if readonly:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True,
                               timeout=SQLITE_TIMEOUT_S)
    else:
        conn = sqlite3.connect(str(db_path), timeout=SQLITE_TIMEOUT_S)
    conn.row_factory = sqlite3.Row
    return conn


def _line_key(line: str):
    return (len(line), line)    # 38, 73, 158 rather than 158, 38, 73


def _utc_arg(value: str) -> str:
    dt = parse_utc(value)
    if dt is None:
        raise argparse.ArgumentTypeError(f"not an ISO 8601 date/time: {value!r}")
    return dt.isoformat()


def _print_live(topology, vehicles_by_line, dropped_by_line, args) -> list[MatchResult]:
    stats = MatchStats()
    all_results: list[MatchResult] = []
    for line in sorted(vehicles_by_line, key=_line_key):
        vehicles = vehicles_by_line[line]
        if args.direction:
            vehicles = [v for v in vehicles if tfl_direction(v.direction) == args.direction]
        branches = topology.get(line, [])
        line_stats = MatchStats()
        results = match_all(vehicles, topology, line_stats)
        stats.merge(line_stats)
        all_results.extend(results)

        shape = ", ".join(f"{b.direction}/{b.branch_index}: {len(b.stops)} stops, {b.arc_source}"
                          for b in branches)
        dropped = dropped_by_line.get(line)
        print(f"\nLine {line}: {len(vehicles)} vehicles"
              + (f" ({dropped} stale dropped, > {args.max_staleness:.0f} s)" if dropped else "")
              + f" | branches: {shape or 'none'}")
        print_matches(results)
        print(line_stats.summary())
    if len(vehicles_by_line) > 1:
        print(f"\nAll lines: {stats.summary()}")
    return all_results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, default=DB_PATH,
                        help=f"SQLite database (default: {DB_PATH})")
    parser.add_argument("--line", default=None,
                        help="line(s), comma-separated (default: every line in route_stops)")
    parser.add_argument("--direction", default=None, choices=["outbound", "inbound"],
                        help="live mode: only show vehicles reporting this direction")
    parser.add_argument("--max-staleness", type=float, default=LIVE_MAX_STALENESS_S,
                        help="live mode: drop positions older than this many seconds "
                             f"(default {LIVE_MAX_STALENESS_S:.0f})")
    parser.add_argument("--historical", action="store_true",
                        help="match every distinct report and write table vehicle_matches")
    parser.add_argument("--since", type=_utc_arg, default=None,
                        help="historical mode: recorded_at >= this (ISO 8601, UTC if no offset)")
    parser.add_argument("--until", type=_utc_arg, default=None,
                        help="historical mode: recorded_at < this")
    parser.add_argument("--rematch", action="store_true",
                        help="historical mode: also re-match rows already in vehicle_matches")
    parser.add_argument("--stops-json", default=None)
    parser.add_argument("--vehicles-json", default=None)
    parser.add_argument("--export-samples", action="store_true")
    parser.add_argument("--out-dir", default="samples")
    parser.add_argument("--out-json", default=None,
                        help="Optional path to write matches as JSON")
    parser.add_argument("--no-geometry", action="store_true",
                        help="Force straight lines between stops (ignore road shapes)")
    args = parser.parse_args(argv)
    lines = [s.strip() for s in args.line.split(",") if s.strip()] if args.line else None

    # ---- Sample JSON topology --------------------------------------------
    if args.stops_json:
        topology = load_topology_from_json(Path(args.stops_json), not args.no_geometry)
        if args.vehicles_json:
            vehicles = load_vehicles_from_json(Path(args.vehicles_json))
            dropped = {}
        else:
            conn = _connect(args.db, readonly=True)
            try:
                vehicles, dropped = [], {}
                for line in topology:
                    fresh, dropped[line] = load_live_vehicles(conn, line, args.max_staleness)
                    vehicles.extend(fresh)
            finally:
                conn.close()
        by_line: dict[str, list[Vehicle]] = {}
        for v in vehicles:
            by_line.setdefault(str(v.line_ref), []).append(v)
        results = _print_live(topology, by_line, dropped, args)
        _write_json(results, args.out_json)
        return 0

    # ---- Historical: writes vehicle_matches ------------------------------
    if args.historical:
        conn = _connect(args.db, readonly=False)
        try:
            topology = load_topology_from_db(conn, lines, not args.no_geometry)
            if not topology:
                print("ERROR: no stops in route_stops", file=sys.stderr)
                return 2
            lines = sorted(topology, key=_line_key)
            out = run_historical(conn, topology, lines, args.since, args.until, args.rematch)
        finally:
            conn.close()
        print(f"Database: {args.db}\nLines: {', '.join(lines)} | matcher {MATCHER_VERSION}"
              + (f" | since {args.since}" if args.since else "")
              + (f" | until {args.until}" if args.until else ""))
        print(f"{out['rows_in_range']} rows → {out['reports']} distinct reports "
              f"({out['repeats_removed']} repeats removed); "
              f"{out['already_matched']} already matched, {out['to_match']} to match, "
              f"{out['unmatched']} without a branch")
        print(out["stats"].summary())
        print(f"Wrote {out['stats'].matched} rows to vehicle_matches")
        return 0

    # ---- Live / export from the database ---------------------------------
    conn = _connect(args.db, readonly=True)
    try:
        if args.export_samples:
            for line in lines or ["38"]:
                export_samples(conn, line, Path(args.out_dir), args.max_staleness)
            return 0

        topology = load_topology_from_db(conn, lines, not args.no_geometry)
        if not topology:
            print(f"ERROR: no stops for line(s) {args.line or '(any)'} "
                  f"(did collector.py run at least once?)", file=sys.stderr)
            return 2
        cycle = latest_cycle(conn)
        by_line, dropped = {}, {}
        for line in topology:
            by_line[line], dropped[line] = load_live_vehicles(conn, line, args.max_staleness, cycle)
    finally:
        conn.close()

    print(f"Database: {args.db}\nLatest cycle: fetched_at {cycle}")
    results = _print_live(topology, by_line, dropped, args)
    _write_json(results, args.out_json)
    return 0


def _write_json(results: list[MatchResult], path: Optional[str]) -> None:
    if not path:
        return
    Path(path).write_text(
        json.dumps({"matcher_version": MATCHER_VERSION,
                    "matches": [r.to_dict() for r in results]}, indent=2),
        encoding="utf-8")
    print(f"\nWrote → {path}")


if __name__ == "__main__":
    sys.exit(main())
