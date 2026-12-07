"""
arrivals.py — Observed stop passages from matched GPS reports (task T07).

The observed passage is the ground truth for ETA (docs/data_contract.md §6):
Countdown and our model are both scored against it.

Steps:
  1. matcher.run_historical fills vehicle_matches for new reports (skip with --no-match).
  2. Reports are grouped into trips: (line_ref, vehicle_journey_ref, date of
     origin_aimed_departure), or (line_ref, vehicle_ref, origin_aimed_departure) when the
     journey ref is missing, and kept apart per vehicle.
  3. Each trip keeps the branch most of its reports matched, and drops off-route reports,
     reports more than BACKWARD_TOLERANCE_M behind the furthest point already reached, and
     reports that would need more than MAX_SPEED_KMH to reach. Small backward moves (GPS
     jitter) are treated as standing still.
  4. When route_arc_m passes a stop's position between two consecutive reports, the
     passage time is interpolated linearly between them. gap_s, the time between the two
     reports, is kept as the uncertainty; passages with gap_s > ARRIVAL_MAX_GAP_S are dropped.
  5. Departure from the origin stop (origin_ref): the same interpolation at
     DEPARTURE_OFFSET_M past that stop. Departure delay = passed_at − origin_aimed_departure.
  6. Table observed_arrivals is rebuilt, and the checks below are printed: time order,
     speeds between passages, stop coverage, departure delays.

A passage is when the GPS position passes the stop's position on the route; for a bus
waiting at a stop it falls somewhere within the wait.

Run:
    python Demo/arrivals.py --db C:\\IACD_data\\bus_data.db
    python Demo/arrivals.py --db ... --show-trip "73|392123|2026-12-06"
"""
from __future__ import annotations

import argparse
import bisect
import sqlite3
import statistics
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

try:
    import matcher
    from contract import ARRIVAL_MAX_GAP_S, DB_PATH, DEPARTURE_OFFSET_M, parse_utc
except ModuleNotFoundError:  # imported as Demo.arrivals from the repository root
    from Demo import matcher
    from Demo.contract import ARRIVAL_MAX_GAP_S, DB_PATH, DEPARTURE_OFFSET_M, parse_utc

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Stored with every row. Change it when the passage logic changes.
ARRIVALS_VERSION = "t07.1"

BACKWARD_TOLERANCE_M = 30.0
MAX_SPEED_KMH        = 80.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS observed_arrivals (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_key               TEXT    NOT NULL,
    vehicle_ref            TEXT    NOT NULL,
    line_ref               TEXT    NOT NULL,
    direction              TEXT,
    branch_index           INTEGER,
    vehicle_journey_ref    TEXT,
    origin_aimed_departure TEXT,
    stop_seq               INTEGER NOT NULL,   -- index of the stop in its branch (0-based)
    atco_code              TEXT,
    stop_position_m        REAL,               -- on the route_arc_m scale
    passed_at              TEXT    NOT NULL,   -- UTC, recorded_at format
    gap_s                  REAL    NOT NULL,   -- time between the two reports around it
    method                 TEXT    NOT NULL,   -- 'passage' | 'departure'
    before_observation_id  INTEGER,
    after_observation_id   INTEGER,
    matcher_version        TEXT,
    arrivals_version       TEXT,
    computed_at            TEXT,
    UNIQUE(trip_key, vehicle_ref, stop_seq, method)
);
CREATE INDEX IF NOT EXISTS idx_arrivals_stop ON observed_arrivals(atco_code, passed_at);
CREATE INDEX IF NOT EXISTS idx_arrivals_vehicle ON observed_arrivals(vehicle_ref, passed_at);
"""

ARRIVAL_COLUMNS = (
    "trip_key", "vehicle_ref", "line_ref", "direction", "branch_index", "vehicle_journey_ref",
    "origin_aimed_departure", "stop_seq", "atco_code", "stop_position_m", "passed_at", "gap_s",
    "method", "before_observation_id", "after_observation_id", "matcher_version",
    "arrivals_version", "computed_at",
)


# --------------------------------------------------------------------------
# Track cleaning and crossings (pure functions, unit-tested)
# --------------------------------------------------------------------------
@dataclass
class Report:
    observation_id: int
    t: float            # recorded_at, seconds since the epoch
    arc: float          # route_arc_m
    off_route: bool = False


@dataclass
class TrackPoint:
    report: Report
    arc: float          # never below an earlier point's arc (jitter flattened)


@dataclass
class Crossing:
    index: int          # which position was crossed
    t: float
    gap_s: float
    before_id: int
    after_id: int


def clean_track(reports: list[Report], drops: Optional[Counter] = None) -> list[TrackPoint]:
    """Time-ordered points that only move forward along the route."""
    drops = drops if drops is not None else Counter()
    max_speed_mps = MAX_SPEED_KMH / 3.6
    track: list[TrackPoint] = []
    for r in sorted(reports, key=lambda r: r.t):
        if r.off_route:
            drops["off_route"] += 1
            continue
        if track:
            last = track[-1]
            dt = r.t - last.report.t
            if dt <= 0:
                drops["same_time"] += 1
                continue
            if r.arc < last.arc - BACKWARD_TOLERANCE_M:
                drops["backward"] += 1
                continue
            if (r.arc - last.arc) / dt > max_speed_mps:
                drops["too_fast"] += 1
                continue
            track.append(TrackPoint(r, max(r.arc, last.arc)))
        else:
            track.append(TrackPoint(r, r.arc))
    return track


def find_crossings(track: list[TrackPoint], positions: list[float],
                   max_gap_s: float = ARRIVAL_MAX_GAP_S) -> tuple[list[Crossing], int]:
    """Interpolated time at which the track passes each position (sorted ascending).

    A position p is passed between points a and b when a.arc < p <= b.arc. Returns the
    crossings and how many were dropped because the two points were > max_gap_s apart.
    """
    crossings, too_long = [], 0
    for a, b in zip(track, track[1:]):
        if b.arc <= a.arc:
            continue
        first = bisect.bisect_right(positions, a.arc)
        last = bisect.bisect_right(positions, b.arc)
        gap = b.report.t - a.report.t
        for i in range(first, last):
            if gap > max_gap_s:
                too_long += 1
                continue
            frac = (positions[i] - a.arc) / (b.arc - a.arc)
            crossings.append(Crossing(i, a.report.t + frac * gap, gap,
                                      a.report.observation_id, b.report.observation_id))
    return crossings, too_long


# --------------------------------------------------------------------------
# Trips
# --------------------------------------------------------------------------
@dataclass
class Trip:
    key: str
    vehicle_ref: str
    line_ref: str
    vehicle_journey_ref: Optional[str]
    origin_ref: Optional[str]
    origin_aimed_departure: Optional[str]
    branch: Optional[matcher.PreparedBranch] = None
    track: Optional[list[TrackPoint]] = None


def trip_key(line_ref, vehicle_ref, journey_ref, origin_aimed, recorded_at) -> str:
    if journey_ref:
        day = (origin_aimed or recorded_at or "")[:10]
        return f"{line_ref}|{journey_ref}|{day}"
    return f"{line_ref}|veh:{vehicle_ref}|{origin_aimed or ''}"


def load_trips(conn, topology: dict[str, list[matcher.PreparedBranch]],
               lines: list[str], stats: Counter, since: Optional[str] = None) -> list[Trip]:
    """Group the current matcher version's matches into trips and clean their tracks.
    since (same text format as recorded_at): only reports recorded from then on, e.g. the
    last hours for the live worker (T17); trips that started earlier are cut there."""
    cols = matcher._columns(conn, "vehicle_observations")
    origin_ref = "o.origin_ref" if "origin_ref" in cols else "NULL"
    origin_aimed = "o.origin_aimed_departure" if "origin_aimed_departure" in cols else "NULL"
    window = " AND m.recorded_at >= ?" if since else ""
    rows = conn.execute(
        f"""SELECT m.observation_id, m.vehicle_ref, m.line_ref, m.direction, m.branch_index,
                   m.vehicle_journey_ref, m.recorded_at, m.route_arc_m, m.arc_source,
                   m.off_route, {origin_ref} AS origin_ref, {origin_aimed} AS origin_aimed
              FROM vehicle_matches m JOIN vehicle_observations o ON o.id = m.observation_id
             WHERE m.matcher_version = ? AND m.line_ref IN ({','.join('?' * len(lines))}){window}""",
        (matcher.MATCHER_VERSION, *lines, *([since] if since else []))).fetchall()

    groups: dict[tuple, dict] = {}
    for r in rows:
        if not r["vehicle_journey_ref"] and not r["origin_aimed"]:
            stats["reports_without_trip_key"] += 1
            continue
        key = trip_key(r["line_ref"], r["vehicle_ref"], r["vehicle_journey_ref"],
                       r["origin_aimed"], r["recorded_at"])
        g = groups.setdefault((key, r["vehicle_ref"]), {"rows": [], "first": r})
        g["rows"].append(r)

    branches = {(b.line_ref, b.direction, b.branch_index): b
                for bs in topology.values() for b in bs}
    trips = []
    for (key, vehicle_ref), g in groups.items():
        first = g["first"]
        trip = Trip(key, vehicle_ref, first["line_ref"], first["vehicle_journey_ref"],
                    first["origin_ref"], first["origin_aimed"])
        votes = Counter((r["direction"], r["branch_index"]) for r in g["rows"])
        (direction, branch_index), _ = votes.most_common(1)[0]
        stats["reports_on_other_branch"] += len(g["rows"]) - votes[(direction, branch_index)]
        branch = branches.get((trip.line_ref, direction, branch_index))
        own = [r for r in g["rows"] if (r["direction"], r["branch_index"]) == (direction, branch_index)]
        if branch is None or any(r["arc_source"] != branch.arc_source for r in own):
            stats["trips_topology_mismatch"] += 1
            continue
        trip.branch = branch
        reports = [Report(r["observation_id"], parse_utc(r["recorded_at"]).timestamp(),
                          r["route_arc_m"], bool(r["off_route"])) for r in own]
        trip.track = clean_track(reports, stats)
        trips.append(trip)
    return trips


def trip_events(trip: Trip, stats: Counter) -> list[dict]:
    """observed_arrivals rows for one trip: stop passages and the origin departure."""
    branch, track = trip.branch, trip.track
    positions = branch.stop_positions_m
    crossings, too_long = find_crossings(track, positions)
    stats["passages_gap_too_long"] += too_long
    events = [(c, c.index, "passage") for c in crossings]

    origin = next((i for i, s in enumerate(branch.stops) if s.atco_code == trip.origin_ref), None)
    if origin is not None:
        dep, dep_too_long = find_crossings(track, [positions[origin] + DEPARTURE_OFFSET_M])
        stats["departures_gap_too_long"] += dep_too_long
        events += [(c, origin, "departure") for c in dep]

    rows = []
    for c, seq, method in events:
        rows.append({
            "trip_key": trip.key, "vehicle_ref": trip.vehicle_ref, "line_ref": trip.line_ref,
            "direction": branch.direction, "branch_index": branch.branch_index,
            "vehicle_journey_ref": trip.vehicle_journey_ref,
            "origin_aimed_departure": trip.origin_aimed_departure,
            "stop_seq": seq, "atco_code": branch.stops[seq].atco_code,
            "stop_position_m": positions[seq],
            "passed_at": _iso(c.t), "_t": c.t, "gap_s": c.gap_s, "method": method,
            "before_observation_id": c.before_id, "after_observation_id": c.after_id,
        })
    return rows


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# Checks
# --------------------------------------------------------------------------
def _pct(values: list[float], p: float) -> float:
    values = sorted(values)
    return values[int(p * (len(values) - 1))]


def checks(trips: list[Trip], events_by_trip: dict[tuple, list[dict]]) -> list[str]:
    out = []
    order_errors, speeds, spanned, passed = 0, [], 0, 0
    delays = []
    for trip in trips:
        rows = events_by_trip.get((trip.key, trip.vehicle_ref), [])
        passages = sorted((r for r in rows if r["method"] == "passage"), key=lambda r: r["stop_seq"])
        for a, b in zip(passages, passages[1:]):
            dt = b["_t"] - a["_t"]
            dist = b["stop_position_m"] - a["stop_position_m"]
            if dt < 0:
                order_errors += 1
            elif dt > 0 and dist > 0:
                speeds.append(dist / dt * 3.6)
        if len(trip.track) >= 2:
            lo, hi = trip.track[0].arc, trip.track[-1].arc
            spanned += sum(1 for p in trip.branch.stop_positions_m if lo < p <= hi)
            passed += len(passages)
        for r in rows:
            if r["method"] == "departure" and r["origin_aimed_departure"]:
                aimed = parse_utc(r["origin_aimed_departure"]).timestamp()
                delays.append(r["_t"] - aimed)

    out.append(f"Time order along each trip: {order_errors} passages earlier than the stop before")
    if speeds:
        bad = sum(1 for s in speeds if s > MAX_SPEED_KMH)
        out.append(f"Speed between consecutive passages: median {statistics.median(speeds):.1f} km/h, "
                   f"p95 {_pct(speeds, .95):.1f} km/h, {bad} of {len(speeds)} above "
                   f"{MAX_SPEED_KMH:.0f} km/h")
    if spanned:
        out.append(f"Stop coverage: {passed} passages of {spanned} stops the tracks span "
                   f"({passed / spanned:.0%})")
    if delays:
        out.append(f"Departure delay vs origin_aimed_departure ({len(delays)} departures): "
                   f"median {statistics.median(delays):.0f} s, "
                   f"p10 {_pct(delays, .1):.0f} s, p90 {_pct(delays, .9):.0f} s")
    return out


# --------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------
def build(conn, lines: Optional[list[str]] = None) -> dict:
    """Rebuild observed_arrivals from vehicle_matches. Returns counts and check lines."""
    topology = matcher.load_topology_from_db(conn, lines)
    lines = sorted(topology, key=matcher._line_key)
    stats: Counter = Counter()
    trips = load_trips(conn, topology, lines, stats)
    events_by_trip = {(t.key, t.vehicle_ref): trip_events(t, stats) for t in trips}

    computed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows = [
        tuple({**e, "matcher_version": matcher.MATCHER_VERSION,
               "arrivals_version": ARRIVALS_VERSION, "computed_at": computed_at}[c]
              for c in ARRIVAL_COLUMNS)
        for events in events_by_trip.values() for e in events
    ]
    conn.executescript(SCHEMA)
    conn.execute("DELETE FROM observed_arrivals")
    conn.executemany(
        f"INSERT INTO observed_arrivals ({', '.join(ARRIVAL_COLUMNS)}) "
        f"VALUES ({', '.join('?' * len(ARRIVAL_COLUMNS))})", rows)
    conn.commit()

    methods = Counter(e["method"] for events in events_by_trip.values() for e in events)
    stats.update({"trips": len(trips), "passages": methods["passage"],
                  "departures": methods["departure"]})
    return {"lines": lines, "stats": stats, "trips": trips, "events": events_by_trip,
            "checks": checks(trips, events_by_trip)}


def show_trip(out: dict, key: str) -> None:
    trips = [t for t in out["trips"] if t.key == key]
    if not trips:
        print(f"No trip {key!r}")
        return
    for trip in trips:
        positions = trip.branch.stop_positions_m
        print(f"\nTrip {trip.key} vehicle {trip.vehicle_ref} | {trip.branch.direction}/"
              f"{trip.branch.branch_index} ({len(trip.branch.stops)} stops) | origin "
              f"{trip.origin_ref} aimed {trip.origin_aimed_departure}")
        print("Kept reports (recorded_at, route_arc_m, next stop):")
        for p in trip.track:
            nxt = bisect.bisect_right(positions, p.arc)
            name = trip.branch.stops[nxt].name if nxt < len(positions) else "(end)"
            print(f"  {_iso(p.report.t)}  {p.arc:8.0f} m  → {name}")
        print("Events:")
        for e in sorted(out["events"][(trip.key, trip.vehicle_ref)], key=lambda e: e["_t"]):
            stop = trip.branch.stops[e["stop_seq"]]
            print(f"  {e['passed_at']}  {e['method']:<9} #{e['stop_seq']:<2} "
                  f"{stop.atco_code} {stop.name} ({e['stop_position_m']:.0f} m, gap {e['gap_s']:.0f} s)")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", type=Path, default=DB_PATH,
                        help=f"SQLite database (default: {DB_PATH})")
    parser.add_argument("--line", default=None,
                        help="line(s), comma-separated (default: every line in route_stops)")
    parser.add_argument("--no-match", action="store_true",
                        help="don't run matcher.py --historical for new reports first")
    parser.add_argument("--show-trip", default=None,
                        help="print one trip's reports and passages for a hand check")
    args = parser.parse_args(argv)
    lines = [s.strip() for s in args.line.split(",") if s.strip()] if args.line else None

    conn = matcher._connect(args.db, readonly=False)
    try:
        if not args.no_match:
            topology = matcher.load_topology_from_db(conn, lines)
            m = matcher.run_historical(conn, topology, sorted(topology, key=matcher._line_key))
            print(f"Matcher {matcher.MATCHER_VERSION}: {m['to_match']} new reports, "
                  f"{m['stats'].matched} matched")
        out = build(conn, lines)
    finally:
        conn.close()

    s = out["stats"]
    print(f"Database: {args.db} | lines {', '.join(out['lines'])} | arrivals {ARRIVALS_VERSION}")
    print(f"{s['trips']} trips → {s['passages']} stop passages and {s['departures']} departures "
          f"written to observed_arrivals")
    print(f"Dropped reports: {s['off_route']} off-route, {s['backward']} backward "
          f"> {BACKWARD_TOLERANCE_M:.0f} m, {s['too_fast']} > {MAX_SPEED_KMH:.0f} km/h, "
          f"{s['same_time']} same time, {s['reports_on_other_branch']} on another branch, "
          f"{s['reports_without_trip_key']} without trip key")
    print(f"Dropped passages: {s['passages_gap_too_long']} with gap > {ARRIVAL_MAX_GAP_S:.0f} s; "
          f"trips skipped for topology mismatch: {s['trips_topology_mismatch']}")
    for line in out["checks"]:
        print(line)
    longest = sorted(out["trips"], key=lambda t: -len(out["events"][(t.key, t.vehicle_ref)]))[:3]
    if longest:
        print("Trips to check by hand: " + ", ".join(f'"{t.key}"' for t in longest))
    if args.show_trip:
        show_trip(out, args.show_trip)
    return 0


if __name__ == "__main__":
    sys.exit(main())
