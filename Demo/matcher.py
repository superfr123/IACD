"""
matcher.py — Minimum spatial route matcher for IACD London Bus (PL1).

Role in the architecture (README §3 Mermaid):
    vehicle_observations ─┐
                          ├──► [THIS MATCHER] ──► matched segment + stop
    route_stops        ───┘

For each vehicle it computes:
    • nearest_stop           Haversine distance to closest stop
    • nearest_segment        point-to-segment distance (local equirectangular
                             projection — accurate to < 1 m over a bus segment)
    • seg_t                  position along segment, t ∈ [0, 1]
    • off_route_flag         segment distance > OFF_ROUTE_THRESHOLD_M

`seg_t` and `seg_from`/`seg_to` are the exact primitives PL2 needs to compute
delay = observed_segment_travel_time − scheduled_segment_travel_time.

Coordinate system: WGS84 (EPSG:4326) decimal degrees ONLY.

Three modes:

    # A) Straight from SQLite (populated by collector.py)
    python matcher.py --line 38 --direction outbound

    # B) From explicit sample JSON files (the "sample JSON" required by spec)
    python matcher.py --stops-json samples/route_38_stops.json \
                      --vehicles-json samples/vehicles_38_latest.json

    # C) Export sample JSON files from the DB (used to produce B)
    python matcher.py --export-samples --line 38 --out-dir samples/
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

DATA_DIR = Path(__file__).resolve().parent / "data"
DB_PATH  = DATA_DIR / "bus_data.db"

OFF_ROUTE_THRESHOLD_M = 100.0
EARTH_RADIUS_M        = 6_371_000.0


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
    direction:   Optional[str]
    recorded_at: Optional[str]
    lat:         float
    lon:         float


@dataclass
class MatchResult:
    vehicle:               Vehicle
    nearest_stop:          Stop
    nearest_stop_distance: float
    seg_from:              Optional[Stop]  = None
    seg_to:                Optional[Stop]  = None
    seg_distance:          Optional[float] = None
    seg_t:                 Optional[float] = None
    off_route:             bool            = False

    def to_dict(self) -> dict:
        return {
            "vehicle_ref": self.vehicle.vehicle_ref,
            "line_ref":    self.vehicle.line_ref,
            "direction":   self.vehicle.direction,
            "recorded_at": self.vehicle.recorded_at,
            "latitude":    self.vehicle.lat,
            "longitude":   self.vehicle.lon,
            "nearest_stop": {
                "atco_code":  self.nearest_stop.atco_code,
                "stop_name":  self.nearest_stop.name,
                "distance_m": round(self.nearest_stop_distance, 1),
            },
            "nearest_segment": (
                None if self.seg_from is None else {
                    "from_atco": self.seg_from.atco_code,
                    "from_name": self.seg_from.name,
                    "to_atco":   self.seg_to.atco_code,
                    "to_name":   self.seg_to.name,
                    "distance_m": round(self.seg_distance, 1),
                    "t":          round(self.seg_t, 3),
                }
            ),
            "off_route_flag": self.off_route,
        }


# --------------------------------------------------------------------------
# Loaders
# --------------------------------------------------------------------------
def _stops_by_branch(rows: Iterable[dict]) -> dict[int, list[Stop]]:
    grouped: dict[int, list[Stop]] = {}
    for r in rows:
        if r.get("lat") is None or r.get("lon") is None:
            continue
        grouped.setdefault(r["branch_index"], []).append(
            Stop(
                branch_index=r["branch_index"],
                sequence_order=r["sequence_order"],
                atco_code=r.get("atco_code"),
                name=r.get("stop_name"),
                lat=float(r["lat"]),
                lon=float(r["lon"]),
            )
        )
    for b in grouped.values():
        b.sort(key=lambda s: s.sequence_order)
    return grouped


def load_stops_from_db(conn, line_ref, direction) -> dict[int, list[Stop]]:
    rows = conn.execute(
        """SELECT branch_index, sequence_order, atco_code, stop_name,
                  latitude AS lat, longitude AS lon
             FROM route_stops
            WHERE line_ref = ? AND direction = ?
            ORDER BY branch_index, sequence_order""",
        (line_ref, direction),
    ).fetchall()
    return _stops_by_branch([dict(r) for r in rows])


def load_stops_from_json(path: Path) -> dict[int, list[Stop]]:
    """Load stops, keeping outbound and inbound branches distinct.

    Exported JSON carries a `direction` field. Both directions use
    branch_index starting at 0, so we offset inbound branch indices by
    1000 to guarantee outbound and inbound stops are never merged into
    the same group of consecutive segments. Mirrors what the DB path in
    _load_stops() does with `offset += max(by_branch) + 1`.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    grouped: dict[int, list[Stop]] = {}
    for s in data.get("stops", []):
        if s.get("lat") is None or s.get("lon") is None:
            continue
        branch = int(s.get("branch_index", 0))
        if s.get("direction") == "inbound":
            branch += 1000
        grouped.setdefault(branch, []).append(
            Stop(
                branch_index=branch,
                sequence_order=int(s["sequence_order"]),
                atco_code=s.get("atco_code"),
                name=s.get("stop_name"),
                lat=float(s["lat"]),
                lon=float(s["lon"]),
            )
        )
    for stops in grouped.values():
        stops.sort(key=lambda x: x.sequence_order)
    return grouped

def load_vehicles_from_db(conn, line_ref) -> list[Vehicle]:
    rows = conn.execute(
        """SELECT vehicle_ref, line_ref, direction_ref, recorded_at,
                  latitude AS lat, longitude AS lon
             FROM vehicle_observations
            WHERE line_ref = ?
              AND id IN (
                  SELECT MAX(id) FROM vehicle_observations
                   WHERE line_ref = ? GROUP BY vehicle_ref
              )""",
        (line_ref, line_ref),
    ).fetchall()
    return [
        Vehicle(
            vehicle_ref=r["vehicle_ref"],
            line_ref=r["line_ref"],
            direction=r["direction_ref"],
            recorded_at=r["recorded_at"],
            lat=float(r["lat"]),
            lon=float(r["lon"]),
        )
        for r in rows if r["lat"] is not None and r["lon"] is not None
    ]


def load_vehicles_from_json(path: Path) -> list[Vehicle]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [
        Vehicle(
            vehicle_ref=v.get("vehicle_ref"),
            line_ref=v.get("line_ref"),
            direction=v.get("direction"),
            recorded_at=v.get("recorded_at"),
            lat=float(v["lat"]),
            lon=float(v["lon"]),
        )
        for v in data.get("vehicles", [])
        if v.get("lat") is not None and v.get("lon") is not None
    ]


# --------------------------------------------------------------------------
# Core matching
# --------------------------------------------------------------------------
def match_vehicle(v: Vehicle, branches: dict[int, list[Stop]]) -> Optional[MatchResult]:
    if not branches:
        return None

    # 1) Nearest segment — iterate every consecutive pair, tracking WHICH BRANCH won.
    #    best = (from_stop, to_stop, branch_index, distance_m, t)
    best = (None, None, None, float("inf"), 0.0)
    p = (v.lat, v.lon)
    for branch_idx, stops in branches.items():
        for i in range(len(stops) - 1):
            a, b = stops[i], stops[i + 1]
            d, t = point_to_segment_m(p, (a.lat, a.lon), (b.lat, b.lon))
            if d < best[3]:
                best = (a, b, branch_idx, d, t)

    a, b, branch_idx, d, t = best

    # 2) Nearest stop — restricted to the WINNING BRANCH.
    #    This is the Fix A change: direction/branch is now correct by construction.
    #    Fallback to global minimum if there are no segments anywhere (edge case:
    #    every branch has < 2 stops, which would only happen with degenerate topology).
    if branch_idx is not None:
        candidate_stops = branches[branch_idx]
    else:
        candidate_stops = [s for stops in branches.values() for s in stops]

    best_stop, best_d = None, float("inf")
    for s in candidate_stops:
        dist = haversine_m(v.lat, v.lon, s.lat, s.lon)
        if dist < best_d:
            best_d, best_stop = dist, s
    if best_stop is None:
        return None

    return MatchResult(
        vehicle=v,
        nearest_stop=best_stop,
        nearest_stop_distance=best_d,
        seg_from=a, seg_to=b,
        seg_distance=d if a is not None else None,
        seg_t=t if a is not None else None,
        off_route=(a is not None and d > OFF_ROUTE_THRESHOLD_M),
    )


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------
def print_matches(results: list[MatchResult]) -> None:
    if not results:
        print("(no matches)")
        return
    header = (f"{'vehicle':<12} {'line':<4} {'lat':>9} {'lon':>10}  "
              f"{'nearest_stop':<14} {'d_stop':>7}  {'segment':<26} "
              f"{'d_seg':>7} {'t':>5} {'off':>3}")
    print(header)
    print("-" * len(header))
    for r in results:
        seg = (f"{r.seg_from.atco_code}→{r.seg_to.atco_code}"
               if r.seg_from else "—")
        t_s = f"{r.seg_t:.2f}" if r.seg_t is not None else "—"
        d_s = f"{r.seg_distance:5.1f}m" if r.seg_distance is not None else "—"
        print(f"{str(r.vehicle.vehicle_ref or '?'):<12} "
              f"{str(r.vehicle.line_ref or '?'):<4} "
              f"{r.vehicle.lat:>9.5f} {r.vehicle.lon:>10.5f}  "
              f"{str(r.nearest_stop.atco_code or '?'):<14} "
              f"{r.nearest_stop_distance:>6.1f}m  "
              f"{seg:<26} {d_s:>7} {t_s:>5} "
              f"{'YES' if r.off_route else '':>3}")
    off = sum(1 for r in results if r.off_route)
    print("-" * len(header))
    print(f"{len(results)} vehicles matched | {off} off-route "
          f"(seg > {OFF_ROUTE_THRESHOLD_M:.0f} m)")


# --------------------------------------------------------------------------
# Export-samples mode: DB → sample JSON files (the "sample JSON" for the spec)
# --------------------------------------------------------------------------
def export_samples(line_ref: str, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        stops = [
            {
                "direction":      r["direction"],
                "branch_index":   r["branch_index"],
                "sequence_order": r["sequence_order"],
                "atco_code":      r["atco_code"],
                "stop_name":      r["stop_name"],
                "lat":            r["latitude"],
                "lon":            r["longitude"],
            }
            for r in conn.execute(
                """SELECT line_ref, direction, branch_index, sequence_order,
                          atco_code, stop_name, latitude, longitude
                     FROM route_stops WHERE line_ref = ?
                    ORDER BY direction, branch_index, sequence_order""",
                (line_ref,),
            )
        ]
        (out_dir / f"route_{line_ref}_stops.json").write_text(
            json.dumps({"line_ref": line_ref,
                        "coordinate_system": "WGS84 (EPSG:4326)",
                        "stops": stops}, indent=2),
            encoding="utf-8",
        )
        print(f"Wrote {len(stops)} stops → route_{line_ref}_stops.json")

        vehicles = [
            {
                "vehicle_ref": r["vehicle_ref"],
                "line_ref":    r["line_ref"],
                "direction":   r["direction_ref"],
                "recorded_at": r["recorded_at"],
                "lat":         r["latitude"],
                "lon":         r["longitude"],
            }
            for r in conn.execute(
                """SELECT vehicle_ref, line_ref, direction_ref, recorded_at,
                          latitude, longitude
                     FROM vehicle_observations
                    WHERE line_ref = ?
                      AND id IN (
                          SELECT MAX(id) FROM vehicle_observations
                           WHERE line_ref = ? GROUP BY vehicle_ref
                      )""",
                (line_ref, line_ref),
            )
        ]
        (out_dir / f"vehicles_{line_ref}_latest.json").write_text(
            json.dumps({"line_ref": line_ref,
                        "coordinate_system": "WGS84 (EPSG:4326)",
                        "vehicles": vehicles}, indent=2),
            encoding="utf-8",
        )
        print(f"Wrote {len(vehicles)} vehicles → vehicles_{line_ref}_latest.json")
    finally:
        conn.close()


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _load_stops(args) -> dict[int, list[Stop]]:
    if args.stops_json:
        return load_stops_from_json(Path(args.stops_json))
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        directions = [args.direction] if args.direction else ["outbound", "inbound"]
        merged, offset = {}, 0
        for d in directions:
            by_branch = load_stops_from_db(conn, args.line, d)
            for b, stops in by_branch.items():
                merged[offset + b] = stops
            if by_branch:
                offset += max(by_branch) + 1
        return merged
    finally:
        conn.close()


def _load_vehicles(args) -> list[Vehicle]:
    if args.vehicles_json:
        return load_vehicles_from_json(Path(args.vehicles_json))
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        return load_vehicles_from_db(conn, args.line)
    finally:
        conn.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--line", default="38")
    parser.add_argument("--direction", default=None,
                        choices=["outbound", "inbound"])
    parser.add_argument("--stops-json", default=None)
    parser.add_argument("--vehicles-json", default=None)
    parser.add_argument("--export-samples", action="store_true")
    parser.add_argument("--out-dir", default="samples")
    parser.add_argument("--out-json", default=None,
                        help="Optional path to write matches as JSON")
    args = parser.parse_args(argv)

    if args.export_samples:
        export_samples(args.line, Path(args.out_dir))
        return 0

    branches = _load_stops(args)
    if not branches:
        print(f"ERROR: no stops for line {args.line} "
              f"(did collector.py run at least once?)", file=sys.stderr)
        return 2

    vehicles = _load_vehicles(args)
    if not vehicles:
        print(f"ERROR: no vehicles for line {args.line}", file=sys.stderr)
        return 2

    results = [m for m in (match_vehicle(v, branches) for v in vehicles) if m]
    print(f"Line {args.line}: {len(vehicles)} vehicles → "
          f"{len(results)} matches against "
          f"{sum(len(v) for v in branches.values())} stops "
          f"across {len(branches)} branch(es)\n")
    print_matches(results)

    if args.out_json:
        Path(args.out_json).write_text(
            json.dumps({"matches": [r.to_dict() for r in results]}, indent=2),
            encoding="utf-8",
        )
        print(f"\nWrote → {args.out_json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())