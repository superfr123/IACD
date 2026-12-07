r"""
coverage.py — Coverage of the collected history and the frozen snapshot (task T09).

Checks that the data written by collector.py and countdown.py can train and backtest the
models (T09 criterion: at least 24–48 h, preferably several days; lines 38, 73 and 158;
gaps, timestamps, volume and Countdown predictions that can be paired):

  * volume by line and London day, and the service profile by hour;
  * collection gaps: BODS fetches (raw_payloads), new Countdown snapshots, the disruption
    polls of countdown.py, and long silences of each line;
  * timestamps: delay to the first fetch of each report, copies per report, report
    interval per bus, clock checks, empty fields;
  * matching (matcher.py) and stop passages (arrivals.py, rebuilt in memory) by line;
  * Countdown pairing: observed passages with a Countdown prediction for the same vehicle
    and stop shortly before;
  * the disruptions seen.

Only reads --db. With --snapshot DIR it first copies --db into DIR with SQLite's backup API
(a consistent copy even while the collector writes), matches the copy's remaining reports
and rebuilds its observed_arrivals, writes the copy's SHA-256 next to it, and reports on
the copy. Later steps only read the snapshot (features.py --no-match, backtest.py --db),
so the hash keeps describing the data the final models were trained on.

Definitions and the freeze procedure: docs/cobertura_dados.md. Writes coverage_<stamp>.md
(in Portuguese, like the other project documents) and coverage_<stamp>.json to
<IACD_DATA_DIR>/reports/ or --out-dir.

Run:
    python Demo/coverage.py                                     # live database, read-only
    python Demo/coverage.py --snapshot C:\IACD_data\snapshots   # the freeze
    python Demo/coverage.py --db C:\IACD_data\snapshots\bus_data_<stamp>.db --out-dir reports
"""
from __future__ import annotations

import argparse
import hashlib
import platform
import sqlite3
import sys
import time
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import pandas as pd

try:
    import arrivals
    import features
    import matcher
    from contract import ARRIVAL_MAX_GAP_S, DATA_DIR, DB_PATH, LIVE_MAX_STALENESS_S, parse_utc
    from report_md import num, pct, save, table
except ModuleNotFoundError:  # imported as Demo.coverage from the repository root
    from Demo import arrivals, features, matcher
    from Demo.contract import ARRIVAL_MAX_GAP_S, DATA_DIR, DB_PATH, LIVE_MAX_STALENESS_S, parse_utc
    from Demo.report_md import num, pct, save, table

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

COVERAGE_VERSION = "t09.1"

# Poll intervals of the collectors (not imported: collector.py configures logging on import).
BODS_POLL_S = 25.0            # collector.BODS_POLL_INTERVAL
COUNTDOWN_POLL_S = 30.0       # countdown.ARRIVALS_INTERVAL_S
DISRUPTIONS_POLL_S = 300.0    # countdown.DISRUPTIONS_INTERVAL_S

BODS_GAP_S = 120.0            # --gap-s: a longer interval between two BODS fetches is a gap
COUNTDOWN_GAP_S = 300.0       # --countdown-gap-s: the same between two new Countdown snapshots
HEARTBEAT_GAP_S = 2 * DISRUPTIONS_POLL_S   # countdown.py missed a round of disruption polls
SILENCE_MIN = 30.0            # --silence-min: a line without a fresh report for this long
WARN_GAP_S = 600.0            # BODS gaps longer than this are also warnings
COMPLETE_DAY_H = 23.0         # a London day with this many hours of BODS fetches is complete
INTERVAL_CAP_S = 1800.0       # longer intervals between two reports of a bus: a break in service
COUNTDOWN_WINDOW_S = 1800.0   # a passage "predicted" by Countdown in the 30 min before it
LOW_PAIRING = 0.5             # warn below this share of passages with a fresh Countdown prediction
MAX_LISTED = 25               # rows of a list shown in the Markdown (the JSON has them all)
COPIES_BINS = (("1", 1, 1), ("2", 2, 2), ("3", 3, 3), ("4-10", 4, 10), (">10", 11, None))
WEEKDAYS_PT = ("seg", "ter", "qua", "qui", "sex", "sáb", "dom")


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def _iso(t) -> Optional[str]:
    if t is None or np.isnan(t):
        return None
    return datetime.fromtimestamp(float(t), timezone.utc).isoformat(timespec="seconds")


def _epoch(col: str) -> str:
    """SQL expression: an ISO 8601 text column as epoch seconds (whole seconds)."""
    return f"CAST(strftime('%s', {col}) AS REAL)"


def _marks(values) -> str:
    return ",".join("?" * len(values))


def _col(conn, sql: str, params=()) -> np.ndarray:
    """The first column of a query as floats, without NULLs."""
    return np.array([r[0] for r in conn.execute(sql, params) if r[0] is not None], dtype=np.float64)


def _london(t) -> pd.DatetimeIndex:
    return pd.to_datetime(np.asarray(t, dtype=np.float64), unit="s", utc=True).tz_convert(features.LONDON)


def _days(t) -> np.ndarray:
    """London date ('YYYY-MM-DD') of each epoch time."""
    return np.asarray(_london(t).strftime("%Y-%m-%d"), dtype=object)


def _quant(values) -> dict:
    v = np.asarray(values, dtype=np.float64)
    v = v[~np.isnan(v)]
    if not len(v):
        return {"n": 0, "median": None, "p90": None, "p99": None, "max": None}
    return {"n": int(len(v)), "median": float(np.median(v)), "p90": float(np.quantile(v, 0.9)),
            "p99": float(np.quantile(v, 0.99)), "max": float(v.max())}


def _share(part, whole) -> Optional[float]:
    return float(part) / whole if whole else None


# --------------------------------------------------------------------------
# Pure functions (unit-tested)
# --------------------------------------------------------------------------
def intervals(times) -> dict:
    """Number of times, first and last, and the median, 95th percentile and largest
    interval between consecutive ones."""
    t = np.sort(np.asarray(times, dtype=np.float64))
    d = np.diff(t)
    out = {"n": int(len(t)), "from": _iso(t[0]) if len(t) else None,
           "to": _iso(t[-1]) if len(t) else None, "median_s": None, "p95_s": None, "max_s": None}
    if len(d):
        out.update(median_s=float(np.median(d)), p95_s=float(np.quantile(d, 0.95)),
                   max_s=float(d.max()))
    return out


def find_gaps(times, threshold_s: float) -> list[dict]:
    """Intervals between consecutive times longer than threshold_s: start, end (ISO UTC)
    and length in seconds."""
    t = np.sort(np.asarray(times, dtype=np.float64))
    d = np.diff(t)
    return [{"start": _iso(t[i]), "end": _iso(t[i + 1]), "s": float(d[i])}
            for i in np.flatnonzero(d > threshold_s)]


def lost_s(gaps: list[dict], cycle_s: float) -> float:
    """Time without data in the gaps: each gap minus one normal cycle."""
    return float(sum(g["s"] - cycle_s for g in gaps))


def covered_by_day(times, gap_s: float) -> dict[str, float]:
    """Seconds of each London day covered by fetches: an interval up to gap_s counts in
    full, on the day it starts; a longer one (a gap) does not count."""
    t = np.sort(np.asarray(times, dtype=np.float64))
    if len(t) < 2:
        return {}
    d = np.diff(t)
    s = pd.Series(np.where(d <= gap_s, d, 0.0)).groupby(_days(t[:-1])).sum()
    return {str(k): float(v) for k, v in s.items()}


def copies_histogram(copies) -> dict[str, int]:
    """How many reports were fetched 1, 2, 3, 4–10 and more than 10 times."""
    c = np.asarray(copies)
    return {label: int(((c >= lo) & ((c <= hi) if hi is not None else True)).sum())
            for label, lo, hi in COPIES_BINS}


def report_intervals(rep: pd.DataFrame, cap_s: float = INTERVAL_CAP_S) -> np.ndarray:
    """Time between consecutive distinct reports of the same bus on the same line, up to
    cap_s (a longer one is a break in service, not a missing report)."""
    s = rep.sort_values(["line_ref", "vehicle_ref", "r"], kind="stable")
    veh = s["vehicle_ref"].astype(str).to_numpy(dtype=object)
    line = s["line_ref"].astype(str).to_numpy(dtype=object)
    d = np.diff(s["r"].to_numpy(dtype=np.float64))
    d = d[(veh[1:] == veh[:-1]) & (line[1:] == line[:-1])]
    return d[(d > 0) & (d <= cap_s)]


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(chunk):
            h.update(block)
    return h.hexdigest()


# --------------------------------------------------------------------------
# Reading the database
# --------------------------------------------------------------------------
def table_rows(conn) -> dict[str, int]:
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    return {n: int(conn.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0]) for n in names}


def bods_fetches(conn) -> tuple[np.ndarray, str]:
    """Times of the BODS fetches: raw_payloads has one row per fetch (even with --raw none);
    older databases only have the fetched_at of the rows stored."""
    if matcher._table_exists(conn, "raw_payloads"):
        t = _col(conn, f"SELECT {_epoch('fetched_at')} FROM raw_payloads WHERE source = 'bods'")
        if len(t):
            return t, "raw_payloads"
    return (_col(conn, f"SELECT DISTINCT {_epoch('fetched_at')} FROM vehicle_observations"),
            "vehicle_observations")


def distinct_reports(conn, lines: list[str]) -> pd.DataFrame:
    """One row per distinct report (line, vehicle, recorded_at): r = recorded_at and
    f = first fetch (epoch s), copies, trip (arrivals.trip_key), delay = f − r, fresh
    (delay ≤ LIVE_MAX_STALENESS_S), and the London day and hour of f."""
    cols = matcher._columns(conn, "vehicle_observations")
    journey = "MAX(vehicle_journey_ref)" if "vehicle_journey_ref" in cols else "NULL"
    aimed = "MAX(origin_aimed_departure)" if "origin_aimed_departure" in cols else "NULL"
    rows = conn.execute(
        f"""SELECT line_ref, vehicle_ref, recorded_at, {_epoch('recorded_at')},
                   MIN({_epoch('fetched_at')}), COUNT(*), {journey}, {aimed}
              FROM vehicle_observations
             WHERE line_ref IN ({_marks(lines)}) AND vehicle_ref IS NOT NULL
               AND recorded_at IS NOT NULL
             GROUP BY line_ref, vehicle_ref, recorded_at""", lines).fetchall()
    # Trip keys from the raw values: pandas would turn a missing journey into NaN.
    trips = [arrivals.trip_key(ln, v, j, a, rec) if (j or a) else None
             for ln, v, rec, _, _, _, j, a in rows]
    df = pd.DataFrame([tuple(r[:6]) for r in rows],
                      columns=["line_ref", "vehicle_ref", "recorded_at", "r", "f", "copies"])
    df["trip"] = trips
    df = df.dropna(subset=["r", "f"]).reset_index(drop=True)
    df["r"] = df["r"].astype(np.float64)
    df["f"] = df["f"].astype(np.float64)
    df["delay"] = df["f"] - df["r"]
    df["fresh"] = df["delay"] <= LIVE_MAX_STALENESS_S
    df["day"] = _days(df["f"])
    df["hour"] = np.asarray(_london(df["f"]).hour, dtype=int)
    return df


# --------------------------------------------------------------------------
# Sections
# --------------------------------------------------------------------------
def volume(conn, rep: pd.DataFrame, fetch_t: np.ndarray, lines: list[str], gap_s: float) -> dict:
    def per_day(sql: str) -> pd.Series:
        rows = conn.execute(sql, lines).fetchall()
        df = pd.DataFrame([tuple(r) for r in rows], columns=["line_ref", "h", "n"]).dropna()
        if df.empty:
            return pd.Series(dtype=float)
        df["day"] = _days(df["h"].to_numpy(dtype=np.float64) * 3600)
        return df.groupby(["line_ref", "day"])["n"].sum()

    hour = "CAST(strftime('%s', {}) AS INTEGER) / 3600"
    obs = per_day(f"SELECT line_ref, {hour.format('fetched_at')} AS h, COUNT(*) FROM vehicle_observations"
                  f" WHERE line_ref IN ({_marks(lines)}) GROUP BY line_ref, h")
    cd = (per_day(f"SELECT line_ref, {hour.format('tfl_timestamp')} AS h, COUNT(*) FROM countdown_predictions"
                  f" WHERE line_ref IN ({_marks(lines)}) GROUP BY line_ref, h")
          if matcher._table_exists(conn, "countdown_predictions") else pd.Series(dtype=float))
    g = rep.groupby(["line_ref", "day"])
    reports, vehicles, trips = g.size(), g["vehicle_ref"].nunique(), g["trip"].nunique()
    fresh_hours = rep[rep["fresh"]].groupby(["line_ref", "day"])["hour"].nunique()

    covered = covered_by_day(fetch_t, gap_s)
    fetches = pd.Series(_days(fetch_t)).value_counts()
    days = sorted(set(fetches.index) | set(rep["day"]))
    by_day = [{"day": d, "line": ln, "rows": int(obs.get((ln, d), 0)),
               "reports": int(reports.get((ln, d), 0)), "vehicles": int(vehicles.get((ln, d), 0)),
               "trips": int(trips.get((ln, d), 0)), "fresh_hours": int(fresh_hours.get((ln, d), 0)),
               "countdown": int(cd.get((ln, d), 0))}
              for d in days for ln in lines]
    by_line = {}
    for ln in lines:
        sel = rep[rep["line_ref"] == ln]
        mine = [x for x in by_day if x["line"] == ln]
        by_line[ln] = {"rows": sum(x["rows"] for x in mine), "reports": int(len(sel)),
                       "vehicles": int(sel["vehicle_ref"].nunique()), "trips": int(sel["trip"].nunique()),
                       "countdown": sum(x["countdown"] for x in mine),
                       "missing_days": [x["day"] for x in mine if not x["reports"]]}
    fetch_days = [{"day": d, "fetches": int(fetches.get(d, 0)), "covered_h": covered.get(d, 0.0) / 3600,
                   "complete": covered.get(d, 0.0) / 3600 >= COMPLETE_DAY_H} for d in days]
    return {"by_day": by_day, "by_line": by_line, "fetch_days": fetch_days}


def service_profile(conn, fetch_t: np.ndarray, lines: list[str], staleness_s: float) -> list[dict]:
    """Mean number of buses with a fresh report (≤ staleness_s old) per BODS fetch, by line,
    London hour and day type (weekday / weekend)."""
    rows = conn.execute(
        f"""SELECT line_ref, {_epoch('fetched_at')}, COUNT(DISTINCT vehicle_ref)
              FROM vehicle_observations
             WHERE line_ref IN ({_marks(lines)})
               AND {_epoch('fetched_at')} - {_epoch('recorded_at')} <= ?
             GROUP BY line_ref, fetched_at""", (*lines, staleness_s)).fetchall()
    fl = _london(fetch_t)
    n_fetch = pd.DataFrame({"hour": np.asarray(fl.hour, dtype=int),
                            "wk": np.asarray(fl.dayofweek >= 5, dtype=int)}).value_counts()
    df = pd.DataFrame([tuple(r) for r in rows], columns=["line_ref", "f", "n"]).dropna()
    lt = _london(df["f"])
    df["hour"], df["wk"] = np.asarray(lt.hour, dtype=int), np.asarray(lt.dayofweek >= 5, dtype=int)
    sums = df.groupby(["line_ref", "hour", "wk"])["n"].sum()
    out = []
    for h in range(24):
        row = {"hour": h}
        for wk, name in ((0, "weekday"), (1, "weekend")):
            n = int(n_fetch.get((h, wk), 0))
            row[name] = {ln: (float(sums.get((ln, h, wk), 0)) / n if n else None) for ln in lines}
        out.append(row)
    return out


def collection_gaps(conn, rep: pd.DataFrame, fetch_t: np.ndarray, lines: list[str], gap_s: float,
                    countdown_gap_s: float, silence_s: float) -> dict:
    bods = {**intervals(fetch_t), "gaps": find_gaps(fetch_t, gap_s)}
    bods["lost_s"] = lost_s(bods["gaps"], BODS_POLL_S)
    countdown = heartbeat = None
    if matcher._table_exists(conn, "countdown_snapshots"):
        t = _col(conn, f"SELECT {_epoch('fetched_at')} FROM countdown_snapshots")
        if len(t):
            countdown = {**intervals(t), "gaps": find_gaps(t, countdown_gap_s),
                         "empty": int(conn.execute("SELECT COUNT(*) FROM countdown_snapshots"
                                                   " WHERE n_predictions = 0").fetchone()[0])}
            countdown["lost_s"] = lost_s(countdown["gaps"], COUNTDOWN_POLL_S)
    if matcher._table_exists(conn, "raw_payloads"):
        t = _col(conn, f"SELECT {_epoch('fetched_at')} FROM raw_payloads WHERE source = 'tfl_disruption'")
        if len(t):
            heartbeat = {"n": int(len(t)), "from": _iso(t.min()), "to": _iso(t.max()),
                         "gaps": find_gaps(t, HEARTBEAT_GAP_S)}
    silences = {}
    for ln in lines:
        found = find_gaps(rep.loc[(rep["line_ref"] == ln) & rep["fresh"], "f"], silence_s)
        silences[ln] = {"n": len(found), "hours": sum(g["s"] for g in found) / 3600, "gaps": found}
    return {"bods": bods, "countdown": countdown, "heartbeat": heartbeat, "silences": silences}


def backwards_rows(conn, lines: list[str]) -> dict[str, int]:
    """Rows whose recorded_at is older than a report of the same bus already fetched (the
    feed went back in time). recorded_at has one text format, so text order is time order."""
    rows = conn.execute(
        f"""SELECT line_ref, COUNT(*) FROM (
                SELECT line_ref, recorded_at,
                       MAX(recorded_at) OVER (PARTITION BY vehicle_ref ORDER BY fetched_at, id
                                              ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS seen
                  FROM vehicle_observations
                 WHERE line_ref IN ({_marks(lines)}) AND vehicle_ref IS NOT NULL
                   AND recorded_at IS NOT NULL)
             WHERE recorded_at < seen GROUP BY line_ref""", lines).fetchall()
    return {ln: 0 for ln in lines} | {r[0]: int(r[1]) for r in rows}


NULL_FIELDS = ("recorded_at", "vehicle_ref", "latitude", "direction", "vehicle_journey_ref",
               "origin_aimed_departure")


def null_counts(conn, lines: list[str]) -> dict[str, dict]:
    cols = matcher._columns(conn, "vehicle_observations")
    fields = [c for c in NULL_FIELDS if c in cols]
    sums = "".join(f", SUM({c} IS NULL)" for c in fields)
    rows = conn.execute(f"SELECT line_ref, COUNT(*){sums} FROM vehicle_observations"
                        f" WHERE line_ref IN ({_marks(lines)}) GROUP BY line_ref", lines).fetchall()
    return {r[0]: {"rows": int(r[1]), **{f: int(r[i + 2] or 0) for i, f in enumerate(fields)}}
            for r in rows}


def timestamps(conn, rep: pd.DataFrame, fetch_t: np.ndarray, lines: list[str]) -> dict:
    start = float(fetch_t.min())
    after = rep[rep["r"] >= start]     # reports recorded before the first fetch: delay censored

    def first(df):
        return {**_quant(df["delay"]), "servable": float(df["fresh"].mean()) if len(df) else None}

    def copies(df):
        c = df["copies"].to_numpy()
        return {"mean": float(c.mean()) if len(c) else None, "max": int(c.max()) if len(c) else None,
                "hist": copies_histogram(c)}

    def interval(d):
        return {**_quant(d), "over_arrival_gap": _share((d > ARRIVAL_MAX_GAP_S).sum(), len(d)),
                "over_staleness": _share((d > LIVE_MAX_STALENESS_S).sum(), len(d))}

    by_line_iv = {ln: report_intervals(rep[rep["line_ref"] == ln]) for ln in lines}
    out = {
        "first_fetch": {"overall": first(after),
                        "by_line": {ln: first(after[after["line_ref"] == ln]) for ln in lines},
                        "recorded_before_start": int((rep["r"] < start).sum())},
        "copies": {"overall": copies(rep), "by_line": {ln: copies(rep[rep["line_ref"] == ln]) for ln in lines}},
        "interval": {"overall": interval(np.concatenate(list(by_line_iv.values()))),
                     "by_line": {ln: interval(d) for ln, d in by_line_iv.items()}},
        "future": int((rep["delay"] < 0).sum()),
        "backwards": backwards_rows(conn, lines),
        "nulls": null_counts(conn, lines),
        "countdown_lag": None, "countdown_negative": None,
    }
    if matcher._table_exists(conn, "countdown_snapshots"):
        out["countdown_lag"] = _quant(_col(
            conn, f"SELECT {_epoch('fetched_at')} - {_epoch('tfl_timestamp')} FROM countdown_snapshots"
                  " WHERE tfl_timestamp IS NOT NULL"))
        out["countdown_negative"] = int(conn.execute(
            "SELECT COUNT(*) FROM countdown_predictions WHERE time_to_station_s < 0").fetchone()[0])
    return out


def matching(conn, rep: pd.DataFrame, lines: list[str]) -> dict:
    """Matches of the current MATCHER_VERSION against the distinct reports recorded up to
    the newest match (the matched window); reports after it are not matched yet."""
    out = {"matcher_version": matcher.MATCHER_VERSION, "window_to": None, "by_line": {},
           "overall": None, "after_window": int(len(rep))}
    if not matcher._table_exists(conn, "vehicle_matches"):
        return out
    rows = conn.execute(
        f"""SELECT line_ref, COUNT(*), SUM(off_route), SUM(direction_source = 'direction_ref'),
                   SUM(direction_source = 'bearing'), SUM(direction_source = 'all'), MAX(recorded_at)
              FROM vehicle_matches WHERE matcher_version = ? AND line_ref IN ({_marks(lines)})
             GROUP BY line_ref""", (matcher.MATCHER_VERSION, *lines)).fetchall()
    ends = [parse_utc(r[6]).timestamp() for r in rows if r[6]]
    if not ends:
        return out
    window = max(ends)

    def one(n_reports, matched, off, by_ref, by_bearing, by_all):
        return {"reports": int(n_reports), "matched": int(matched), "share": _share(matched, n_reports),
                "off_route": _share(off, matched), "direction_ref": _share(by_ref, matched),
                "bearing": _share(by_bearing, matched), "all": _share(by_all, matched)}

    stats = {r[0]: [int(x or 0) for x in r[1:6]] for r in rows}
    total = np.zeros(6, dtype=np.int64)
    for ln in lines:
        values = [int(((rep["line_ref"] == ln) & (rep["r"] <= window)).sum()), *stats.get(ln, [0] * 5)]
        out["by_line"][ln] = one(*values)
        total += values
    out.update(window_to=_iso(window), overall=one(*total), after_window=int((rep["r"] > window).sum()))
    return out


DROP_KEYS = ("off_route", "backward", "too_fast", "same_time", "reports_on_other_branch",
             "reports_without_trip_key")


def passages(conn, topology: dict, lines: list[str]) -> tuple[dict, pd.DataFrame]:
    """Trips and stop passages rebuilt in memory with arrivals.py, by line (nothing written).
    Returns the counts and the passages (line_ref, vehicle_ref, atco_code, t). per_trip:
    passages per trip, over the trips with at least one."""
    by_line, frames = {}, []
    all_counts, all_gaps, all_per_trip = Counter(), [], []
    matched = matcher._table_exists(conn, "vehicle_matches")
    for ln in lines:
        if not matched or ln not in topology:
            continue
        stats = Counter()
        trips = arrivals.load_trips(conn, topology, [ln], stats)
        per_trip, gaps, rows = [], [], []
        spanned = passed = departures = 0
        for trip in trips:
            events = arrivals.trip_events(trip, stats)
            mine = [e for e in events if e["method"] == "passage"]
            departures += len(events) - len(mine)
            per_trip.append(len(mine))
            gaps += [e["gap_s"] for e in mine]
            rows += [(ln, trip.vehicle_ref, e["atco_code"], e["_t"]) for e in mine]
            if len(trip.track) >= 2:
                lo, hi = trip.track[0].arc, trip.track[-1].arc
                spanned += sum(1 for p in trip.branch.stop_positions_m if lo < p <= hi)
                passed += len(mine)
        counts = {"trips": len(trips), "trips_with_passages": sum(1 for n in per_trip if n),
                  "track_reports": sum(len(t.track) for t in trips),
                  **{k: int(stats[k]) for k in DROP_KEYS},
                  "trips_topology_mismatch": int(stats["trips_topology_mismatch"]),
                  "passages": sum(per_trip), "departures": departures,
                  "passages_gap_too_long": int(stats["passages_gap_too_long"]),
                  "spanned_stops": spanned, "passed_stops": passed}
        # Many "trips" are a bus standing at a terminus (7 Dec: ~90% of the trips without a
        # passage, under 200 m of track): per_trip counts only the trips with a passage.
        moving = [n for n in per_trip if n]
        by_line[ln] = {**counts, "stop_coverage": _share(passed, spanned),
                       "per_trip": _quant(moving), "gap_s": _quant(gaps)}
        all_counts.update(counts)
        all_gaps += gaps
        all_per_trip += moving
        frames.append(pd.DataFrame(rows, columns=["line_ref", "vehicle_ref", "atco_code", "t"]))
    overall = {**{k: int(v) for k, v in all_counts.items()},
               "stop_coverage": _share(all_counts["passed_stops"], all_counts["spanned_stops"]),
               "per_trip": _quant(all_per_trip), "gap_s": _quant(all_gaps)}
    pas = (pd.concat(frames, ignore_index=True) if frames
           else pd.DataFrame(columns=["line_ref", "vehicle_ref", "atco_code", "t"]))
    return {"arrivals_version": arrivals.ARRIVALS_VERSION, "by_line": by_line, "overall": overall}, pas


def countdown_pairing(conn, pas: pd.DataFrame, lines: list[str], cd_from: Optional[float]) -> Optional[dict]:
    """For each observed passage since Countdown collection began, the newest Countdown
    prediction for the same vehicle and stop made at or before it (features.add_countdown
    with t = the passage time): its age and the error of its expected arrival."""
    if cd_from is None or pas.empty:
        return None
    df = pas[pas["t"].astype(np.float64) >= cd_from].reset_index(drop=True)
    if df.empty:
        return None
    df["t"] = df["t"].astype(np.float64)
    features.add_countdown(conn, df, lines)
    age = df["countdown_age_s"].to_numpy(dtype=np.float64)
    err = np.abs(df["countdown_eta_s"].to_numpy(dtype=np.float64))
    line = np.asarray(df["line_ref"], dtype=object)
    fresh_all = age <= LIVE_MAX_STALENESS_S        # NaN (no prediction) compares False
    within_all = age <= COUNTDOWN_WINDOW_S

    def one(m):
        fresh, within = m & fresh_all, m & within_all
        return {"passages": int(m.sum()), "fresh": _share(fresh.sum(), m.sum()),
                "within_30min": _share(within.sum(), m.sum()),
                "median_age_s": float(np.median(age[within])) if within.any() else None,
                "last_abs_error_s": float(np.median(err[fresh])) if fresh.any() else None}
    return {"from": _iso(cd_from), "overall": one(np.ones(len(df), dtype=bool)),
            "by_line": {ln: one(line == ln) for ln in lines}}


def countdown_ids(conn, rep: pd.DataFrame, lines: list[str]) -> dict:
    """Do the Countdown keys join ours? Vehicles (by line and UTC day) seen in both feeds,
    and Countdown stops (naptanId) in route_stops."""
    if not matcher._table_exists(conn, "countdown_predictions"):
        return {}
    cd = {tuple(r) for r in conn.execute(
        f"""SELECT DISTINCT line_ref, vehicle_ref, substr(tfl_timestamp, 1, 10) FROM countdown_predictions
             WHERE line_ref IN ({_marks(lines)}) AND vehicle_ref IS NOT NULL""", lines)}
    bods = set(zip(rep["line_ref"].astype(str), rep["vehicle_ref"].astype(str), rep["recorded_at"].str[:10]))
    cd_days = {d for _, _, d in cd}
    stops_cd = {tuple(r) for r in conn.execute(
        f"SELECT DISTINCT line_ref, atco_code FROM countdown_predictions"
        f" WHERE line_ref IN ({_marks(lines)}) AND atco_code IS NOT NULL", lines)}
    stops_route = {tuple(r) for r in conn.execute(
        f"SELECT DISTINCT line_ref, atco_code FROM route_stops"
        f" WHERE line_ref IN ({_marks(lines)}) AND atco_code IS NOT NULL", lines)}
    out = {}
    for ln in lines:
        c = {x for x in cd if x[0] == ln}
        b = {x for x in bods if x[0] == ln and x[2] in cd_days}
        sc, sr = {x for x in stops_cd if x[0] == ln}, {x for x in stops_route if x[0] == ln}
        out[ln] = {"countdown_vehicle_days": len(c), "countdown_in_bods": _share(len(c & bods), len(c)),
                   "bods_vehicle_days": len(b), "bods_in_countdown": _share(len(b & cd), len(b)),
                   "countdown_stops": len(sc), "countdown_stops_on_route": _share(len(sc & sr), len(sc)),
                   "route_stops": len(sr), "route_stops_in_countdown": _share(len(sr & sc), len(sr))}
    return out


def disruptions(conn, lines: list[str]) -> list[dict]:
    if not matcher._table_exists(conn, "line_disruptions"):
        return []
    rows = conn.execute(
        f"""SELECT line_ref, category, type, created, last_update, first_seen_at, last_seen_at,
                   description, affected_stops
              FROM line_disruptions WHERE line_ref IN ({_marks(lines)})
             ORDER BY first_seen_at, line_ref""", lines).fetchall()
    return [{"line": r[0], "category": r[1], "type": r[2], "created": r[3] or None,
             "last_update": r[4], "first_seen": r[5], "last_seen": r[6], "description": r[7],
             "affected_stops": len([s for s in (r[8] or "").split(",") if s])} for r in rows]


# --------------------------------------------------------------------------
# Snapshot
# --------------------------------------------------------------------------
def make_snapshot(src: Path, out_dir: Path, lines: Optional[list[str]] = None,
                  log: Callable[[str], None] = print) -> tuple[Path, dict]:
    """Copy src into out_dir/bus_data_<stamp>.db with the SQLite backup API, match the
    copy's remaining reports and rebuild its observed_arrivals, then write the copy's
    SHA-256 to <copy>.sha256. Only the copy is written; it is removed if a step fails."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    taken = datetime.now(timezone.utc)
    dst = out_dir / f"bus_data_{taken.strftime('%Y%m%dT%H%M%SZ')}.db"
    if dst.exists():
        raise SystemExit(f"ERROR: {dst} already exists")
    started = time.monotonic()
    target = sqlite3.connect(str(dst))
    try:
        source = matcher._connect(src, readonly=True)
        try:
            source.backup(target)
        finally:
            source.close()
        copy_s = time.monotonic() - started
        log(f"Copied {src} to {dst} in {copy_s:.1f} s")
        target.row_factory = sqlite3.Row
        topology = matcher.load_topology_from_db(target, lines)
        m = matcher.run_historical(target, topology, sorted(topology, key=matcher._line_key))
        log(f"Matcher {matcher.MATCHER_VERSION} on the copy: {m['to_match']} new reports, "
            f"{m['stats'].matched} matched")
        a = arrivals.build(target, lines)
        log(f"observed_arrivals rebuilt on the copy: {a['stats']['trips']} trips, "
            f"{a['stats']['passages']} passages")
    except BaseException:
        target.close()
        dst.unlink(missing_ok=True)
        raise
    target.close()
    digest = sha256_file(dst)
    sha_path = dst.with_name(dst.name + ".sha256")
    sha_path.write_text(f"{digest}  {dst.name}\n", encoding="utf-8", newline="\n")
    return dst, {
        "path": str(dst), "source": str(src), "taken_at": taken.isoformat(timespec="seconds"),
        "bytes": dst.stat().st_size, "sha256": digest, "sha256_file": sha_path.name,
        "copy_s": copy_s, "total_s": time.monotonic() - started,
        "matcher": {"version": matcher.MATCHER_VERSION, "new_reports": int(m["to_match"]),
                    "matched": int(m["stats"].matched), "already_matched": int(m["already_matched"])},
        "arrivals": {"version": arrivals.ARRIVALS_VERSION, "trips": int(a["stats"]["trips"]),
                     "passages": int(a["stats"]["passages"]), "departures": int(a["stats"]["departures"])},
    }


# --------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------
def run(db_path: Path, lines: Optional[list[str]] = None, gap_s: float = BODS_GAP_S,
        countdown_gap_s: float = COUNTDOWN_GAP_S, silence_min: float = SILENCE_MIN,
        snapshot: Optional[dict] = None, log: Callable[[str], None] = print) -> dict:
    db_path = Path(db_path)
    conn = matcher._connect(db_path, readonly=True)
    try:
        return _run(conn, db_path, lines, gap_s, countdown_gap_s, silence_min, snapshot, log)
    finally:
        conn.close()


def _run(conn, db_path, lines, gap_s, countdown_gap_s, silence_min, snapshot, log) -> dict:
    warnings: list[str] = []
    clock = [time.monotonic()]

    def step(name: str) -> None:
        now = time.monotonic()
        log(f"{name} in {now - clock[0]:.1f} s")
        clock[0] = now

    topology = matcher.load_topology_from_db(conn)
    lines = sorted(lines or topology, key=matcher._line_key)
    if not lines:
        raise SystemExit("ERROR: no lines in route_stops; give --line")
    for ln in lines:
        if ln not in topology:
            warnings.append(f"Linha {ln} sem topologia em `route_stops`: sem matching nem passagens.")
    tables = table_rows(conn)
    fetch_t, fetch_source = bods_fetches(conn)
    if not len(fetch_t):
        raise SystemExit(f"ERROR: no BODS fetch in {db_path}")
    rep = distinct_reports(conn, lines)
    if rep.empty:
        raise SystemExit(f"ERROR: no reports of lines {', '.join(lines)} in {db_path}")
    step(f"Tables and {len(rep):,} distinct reports")

    cd_t = (_col(conn, f"SELECT MIN({_epoch('fetched_at')}) FROM countdown_snapshots")
            if matcher._table_exists(conn, "countdown_snapshots") else np.array([]))
    cd_from = float(cd_t[0]) if len(cd_t) else None
    vol = volume(conn, rep, fetch_t, lines, gap_s)
    profile = service_profile(conn, fetch_t, lines, LIVE_MAX_STALENESS_S)
    step("Volume and service profile")
    gaps = collection_gaps(conn, rep, fetch_t, lines, gap_s, countdown_gap_s, silence_min * 60)
    ts = timestamps(conn, rep, fetch_t, lines)
    step("Gaps and timestamps")
    match = matching(conn, rep, lines)
    pas_counts, pas = passages(conn, topology, lines)
    step(f"Matching and {len(pas):,} passages")
    pairing = countdown_pairing(conn, pas, lines, cd_from)
    ids = countdown_ids(conn, rep, lines)
    dis = disruptions(conn, lines)
    step("Countdown pairing and disruptions")

    span_h = float(fetch_t.max() - fetch_t.min()) / 3600
    size = db_path.stat().st_size
    complete = sum(d["complete"] for d in vol["fetch_days"])
    big = [g for g in gaps["bods"]["gaps"] if g["s"] > WARN_GAP_S]
    if span_h < 48:
        warnings.append(f"Só {num(span_h, 1)} h de recolha: o critério pede 24–48 h no mínimo, "
                        "de preferência vários dias.")
    if big:
        longest = max(big, key=lambda g: g["s"])
        warnings.append(f"Falhas da recolha BODS com mais de {num(WARN_GAP_S / 60)} min: {len(big)} "
                        f"(a maior: {_dur(longest['s'])} a partir de {_when(longest['start'])}).")
    if gaps["heartbeat"] and gaps["heartbeat"]["gaps"]:
        warnings.append(f"Intervalos de mais de {num(HEARTBEAT_GAP_S)} s sem pedidos de disrupções do "
                        f"`countdown.py` (processo parado): {len(gaps['heartbeat']['gaps'])} (secção 3.2).")
    for ln, v in vol["by_line"].items():
        if v["missing_days"]:
            warnings.append(f"Linha {ln} sem relatos em {', '.join(_day(d) for d in v['missing_days'])}.")
    if match["window_to"] is None:
        warnings.append(f"Sem matching da versão {matcher.MATCHER_VERSION}: as secções 5 e 6 ficam vazias. "
                        "Correr `features.py` ou `matcher.py --historical` antes, ou usar `--snapshot`.")
    elif match["after_window"]:
        warnings.append(f"Relatos distintos depois do fim do matching ({_when(match['window_to'])}), ainda "
                        f"sem matching: {num(match['after_window'])}. As secções 5 e 6 só vão até aí; "
                        "correr `features.py` ou `matcher.py --historical` antes, ou usar `--snapshot`.")
    if pairing and pairing["overall"]["fresh"] is not None and pairing["overall"]["fresh"] < LOW_PAIRING:
        warnings.append(f"Só {pct(pairing['overall']['fresh'])} das passagens têm uma previsão Countdown "
                        f"com até {num(LIVE_MAX_STALENESS_S)} s.")
    if ts["future"]:
        warnings.append(f"Relatos com `recorded_at` depois do pedido que os trouxe: {num(ts['future'])}.")

    ff = ts["first_fetch"]["overall"]
    summary = {
        "from": _iso(fetch_t.min()), "to": _iso(fetch_t.max()), "hours": span_h,
        "days": len(vol["fetch_days"]), "complete_days": int(complete),
        "lines_every_day": {ln: not v["missing_days"] for ln, v in vol["by_line"].items()},
        "bods_gaps": len(gaps["bods"]["gaps"]), "bods_longest_gap_s": gaps["bods"]["max_s"],
        "bods_lost_s": gaps["bods"]["lost_s"],
        "first_fetch_median_s": ff["median"], "servable": ff["servable"], "future": ts["future"],
        "rows": sum(v["rows"] for v in vol["by_line"].values()), "reports": int(len(rep)),
        "trips": int(rep["trip"].nunique()),
        "countdown_predictions": sum(v["countdown"] for v in vol["by_line"].values()),
        "matched_share": (match["overall"] or {}).get("share"), "matched_to": match["window_to"],
        "not_matched_yet": match["after_window"],
        "passages": pas_counts["overall"].get("passages", 0),
        "countdown_fresh": (pairing or {}).get("overall", {}).get("fresh"),
        "countdown_within_30min": (pairing or {}).get("overall", {}).get("within_30min"),
    }
    return {
        "coverage_version": COVERAGE_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "inputs": {"database": str(db_path), "bytes": size,
                   "bytes_per_day": size / (span_h / 24) if span_h else None,
                   "lines": lines, "fetch_source": fetch_source,
                   "countdown_from": _iso(cd_from) if cd_from is not None else None,
                   "tables": tables, "snapshot": snapshot},
        "parameters": {"gap_s": gap_s, "countdown_gap_s": countdown_gap_s,
                       "heartbeat_gap_s": HEARTBEAT_GAP_S, "silence_min": silence_min,
                       "staleness_s": LIVE_MAX_STALENESS_S, "arrival_max_gap_s": ARRIVAL_MAX_GAP_S,
                       "interval_cap_s": INTERVAL_CAP_S, "countdown_window_s": COUNTDOWN_WINDOW_S,
                       "complete_day_h": COMPLETE_DAY_H, "warn_gap_s": WARN_GAP_S},
        "warnings": warnings, "summary": summary, "volume": vol, "profile": profile,
        "gaps": gaps, "timestamps": ts, "matching": match, "passages": pas_counts,
        "countdown_pairing": pairing, "countdown_ids": ids, "disruptions": dis,
        "versions": {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
                     "numpy": np.__version__, "pandas": pd.__version__,
                     "matcher": matcher.MATCHER_VERSION, "arrivals": arrivals.ARRIVALS_VERSION},
    }


# --------------------------------------------------------------------------
# Report (Portuguese, like docs/)
# --------------------------------------------------------------------------
def _when(iso: Optional[str]) -> str:
    """An ISO UTC time as London 'dd/mm HH:MM'."""
    dt = parse_utc(iso)
    return "—" if dt is None else dt.astimezone(features.LONDON).strftime("%d/%m %H:%M")


def _day(d: str) -> str:
    return f"{d[8:10]}/{d[5:7]} ({WEEKDAYS_PT[date.fromisoformat(d).weekday()]})"


def _dur(s: Optional[float]) -> str:
    if s is None:
        return "—"
    if s < 120:
        return f"{num(s)} s"
    if s < 7200:
        return f"{num(s / 60, 1)} min"
    return f"{num(s / 3600, 1)} h"


def _cell(text: Optional[str], limit: int = 140) -> str:
    t = " ".join(str(text or "").split()).replace("|", "/")
    return t if len(t) <= limit else t[:limit - 1] + "…"


def _gap_rows(gaps: list[dict]) -> list[list[str]]:
    return [[_when(g["start"]), _when(g["end"]), _dur(g["s"])] for g in gaps[:MAX_LISTED]]


def _more(items: list, shown: int = MAX_LISTED) -> list[str]:
    return [f"… e mais {len(items) - shown} (todas no JSON).", ""] if len(items) > shown else []


def _bool(v: bool) -> str:
    return "sim" if v else "não"


def report_markdown(r: dict) -> str:
    i, p, s = r["inputs"], r["parameters"], r["summary"]
    vol, g, ts, m, pa = r["volume"], r["gaps"], r["timestamps"], r["matching"], r["passages"]
    lines = i["lines"]
    out = [f"# Cobertura dos dados recolhidos (T09) — {r['created_at'][:16].replace('T', ' ')} UTC", "",
           f"Gerado por `Demo/coverage.py` {r['coverage_version']} (`docs/cobertura_dados.md`). "
           "Horas de Londres (iguais a UTC em dezembro).", "",
           "## Entradas", "",
           f"- **Base de dados:** `{i['database']}` ({num(i['bytes'] / 1e6)} MB, cerca de "
           f"{num((i['bytes_per_day'] or 0) / 1e6)} MB por dia de recolha), aberta só para leitura.",
           f"- **Linhas:** {', '.join(lines)}. Matcher {r['versions']['matcher']}, "
           f"passagens {r['versions']['arrivals']}.",
           f"- **Período:** pedidos BODS de {_when(s['from'])} a {_when(s['to'])} "
           f"({num(s['hours'], 1)} h, de `{i['fetch_source']}`); Countdown desde {_when(i['countdown_from'])}.",
           "- **Tabelas:** " + ", ".join(f"`{k}` {num(v)}" for k, v in i["tables"].items()) + "."]
    snap = i["snapshot"]
    if snap:
        out.append(f"- **Snapshot:** `{snap['path']}`, SHA-256 `{snap['sha256']}` (secção 8).")
    out.append("")
    if r["warnings"]:
        out += ["**Avisos:**", "", *[f"- {w}" for w in r["warnings"]], ""]

    pair = r["countdown_pairing"]
    ff = ts["first_fetch"]["overall"]
    out += ["## 1. Resumo face ao critério", "",
            "Critério da T09: acumular 24–48 h no mínimo (de preferência vários dias); verificar a "
            "cobertura das linhas 38, 73 e 158, as lacunas, os timestamps, o volume e as previsões "
            "Countdown emparelháveis; guardar snapshot e relatório.", ""]
    out += table(["Ponto", "Resultado"], [
        ["Duração", f"{num(s['hours'], 1)} h; dias completos (≥ {num(p['complete_day_h'])} h de pedidos "
                    f"BODS): {s['complete_days']} de {s['days']}"],
        ["Linhas em todos os dias", ", ".join(f"{ln}: {_bool(v)}" for ln, v in s["lines_every_day"].items())],
        ["Lacunas BODS", f"com mais de {num(p['gap_s'])} s: {s['bods_gaps']}; maior intervalo "
                         f"{_dur(s['bods_longest_gap_s'])}; cerca de {_dur(s['bods_lost_s'])} sem dados"],
        ["Timestamps", f"1.ª receção {num(ff['median'])} s depois do GPS (mediana), p99 {num(ff['p99'])} s; "
                       f"{pct(ff['servable'], 2)} servíveis (≤ {num(p['staleness_s'])} s); "
                       f"no futuro: {num(s['future'])}"],
        ["Volume", f"{num(s['rows'])} linhas BODS, {num(s['reports'])} relatos distintos, "
                   f"{num(s['trips'])} viagens, {num(s['countdown_predictions'])} previsões Countdown"],
        ["Matching", f"{pct(s['matched_share'], 1)} dos relatos até {_when(s['matched_to'])}; "
                     f"depois, ainda sem matching: {num(s['not_matched_yet'])}"],
        ["Countdown emparelhável", f"{pct(s['countdown_fresh'], 1)} de {num(s['passages'])} passagens "
                                   f"com previsão ≤ {num(p['staleness_s'])} s antes; "
                                   f"{pct(s['countdown_within_30min'], 1)} com previsão nos 30 min antes"],
        ["Snapshot", f"`{Path(snap['path']).name}`, SHA-256 `{snap['sha256'][:16]}…`" if snap
                     else "não feito nesta execução (`--snapshot`)"],
    ], align="ll")

    out += ["## 2. Volume", "", "### 2.1 Por dia e linha", "",
            "*Linhas BODS*: linhas de `vehicle_observations` (com repetições). *Relatos*: relatos "
            "distintos (veículo, `recorded_at`), no dia da primeira receção. *Viagens*: "
            "`vehicle_journey_ref` + dia. *Horas*: horas do dia com algum relato recente (≤ 300 s).", ""]
    rows = [[_day(x["day"]), x["line"], num(x["rows"]), num(x["reports"]), num(x["vehicles"]),
             num(x["trips"]), num(x["fresh_hours"]), num(x["countdown"])] for x in vol["by_day"]]
    rows += [["**Total**", ln, num(v["rows"]), num(v["reports"]), num(v["vehicles"]), num(v["trips"]),
              "", num(v["countdown"])] for ln, v in vol["by_line"].items()]
    out += table(["Dia", "Linha", "Linhas BODS", "Relatos", "Autocarros", "Viagens", "Horas",
                  "Previsões Countdown"], rows)
    out += ["### 2.2 Pedidos BODS por dia", ""]
    out += table(["Dia", "Pedidos", "Horas cobertas", "Completo"],
                 [[_day(x["day"]), num(x["fetches"]), num(x["covered_h"], 1), _bool(x["complete"])]
                  for x in vol["fetch_days"]])
    out += ["### 2.3 Perfil do serviço", "",
            "Média de autocarros com relato recente (≤ 300 s) por pedido BODS, por hora de Londres.", ""]
    header = ["Hora", *[f"{ln} útil" for ln in lines], *[f"{ln} fim de semana" for ln in lines]]
    out += table(header, [[f"{x['hour']:02d} h", *[num(x["weekday"][ln], 1) for ln in lines],
                           *[num(x["weekend"][ln], 1) for ln in lines]] for x in r["profile"]])

    b, cd, hb = g["bods"], g["countdown"], g["heartbeat"]
    out += ["## 3. Lacunas de recolha", "", "### 3.1 BODS", "",
            f"Pedidos: {num(b['n'])}; intervalo mediano {num(b['median_s'], 1)} s, p95 {num(b['p95_s'], 1)} s, "
            f"máximo {_dur(b['max_s'])}. Lacunas com mais de {num(p['gap_s'])} s: {len(b['gaps'])}, cerca de "
            f"{_dur(b['lost_s'])} sem dados (cada lacuna menos um ciclo de {num(BODS_POLL_S)} s).", ""]
    if b["gaps"]:
        out += table(["Início", "Fim", "Duração"], _gap_rows(b["gaps"])) + _more(b["gaps"])
    out += ["### 3.2 Countdown", ""]
    if cd:
        out += [f"Respostas novas guardadas (só quando o `timestamp` da TfL avança): {num(cd['n'])}; "
                f"intervalo mediano {num(cd['median_s'], 1)} s, p95 {num(cd['p95_s'], 1)} s, máximo "
                f"{_dur(cd['max_s'])}; respostas sem previsões: {num(cd['empty'])}. Lacunas com mais de "
                f"{num(p['countdown_gap_s'])} s: {len(cd['gaps'])}.", ""]
        if cd["gaps"]:
            out += table(["Início", "Fim", "Duração"], _gap_rows(cd["gaps"])) + _more(cd["gaps"])
    else:
        out += ["Sem `countdown_snapshots`.", ""]
    if hb:
        out += [f"Pedidos de disrupções do `countdown.py` (um por linha a cada {num(DISRUPTIONS_POLL_S)} s, "
                f"mesmo sem disrupções): {num(hb['n'])}, de {_when(hb['from'])} a {_when(hb['to'])}. "
                f"Intervalos de mais de {num(p['heartbeat_gap_s'])} s (o processo parado): {len(hb['gaps'])}.", ""]
        if hb["gaps"]:
            out += table(["Início", "Fim", "Duração"], _gap_rows(hb["gaps"])) + _more(hb["gaps"])
    out += ["### 3.3 Silêncios por linha", "",
            f"Períodos de {num(p['silence_min'])} min ou mais sem nenhum relato recente da linha: "
            "quase sempre a noite sem serviço; também aparecem as lacunas da recolha.", ""]
    out += table(["Linha", "Silêncios", "Horas"],
                 [[ln, num(v["n"]), num(v["hours"], 1)] for ln, v in g["silences"].items()])
    rows = [[ln, _when(x["start"]), _when(x["end"]), _dur(x["s"])]
            for ln, v in g["silences"].items() for x in v["gaps"][:10]]
    if rows:
        out += table(["Linha", "Início", "Fim", "Duração"], rows)
        if any(v["n"] > 10 for v in g["silences"].values()):
            out += ["Só os 10 primeiros de cada linha; todos no JSON.", ""]

    out += ["## 4. Timestamps", "", "### 4.1 Primeira receção de cada relato", "",
            "Tempo do `recorded_at` (GPS) à primeira resposta BODS com o relato. Ficam de fora os relatos "
            f"gravados antes do primeiro pedido: {num(ts['first_fetch']['recorded_before_start'])}. "
            f"*Servíveis*: até {num(p['staleness_s'])} s, o limite do worker.", ""]
    q = ts["first_fetch"]
    out += table(["Grupo", "Relatos", "Mediana (s)", "p90 (s)", "p99 (s)", "Máximo", "Servíveis"],
                 [[name, num(v["n"]), num(v["median"]), num(v["p90"]), num(v["p99"]), _dur(v["max"]),
                   pct(v["servable"], 2)]
                  for name, v in [("Todas", q["overall"]), *[(f"Linha {k}", x) for k, x in q["by_line"].items()]]])
    out += ["### 4.2 Repetições", "",
            "O BODS repete o último relato de cada autocarro até chegar outro: número de respostas com "
            "o mesmo relato.", ""]
    c = ts["copies"]
    out += table(["Grupo", "Média", "1", "2", "3", "4–10", "> 10", "Máximo"],
                 [[name, num(v["mean"], 2), *[num(v["hist"][k]) for k, _, _ in COPIES_BINS], num(v["max"])]
                  for name, v in [("Todas", c["overall"]), *[(f"Linha {k}", x) for k, x in c["by_line"].items()]]])
    out += ["### 4.3 Intervalo entre relatos do mesmo autocarro", "",
            f"Entre relatos distintos consecutivos do mesmo autocarro e linha, até {num(p['interval_cap_s'] / 60)} "
            f"min (mais é uma pausa no serviço). Acima de {num(p['arrival_max_gap_s'])} s a passagem numa "
            "paragem não é interpolada (T07).", ""]
    iv = ts["interval"]
    out += table(["Grupo", "Intervalos", "Mediana (s)", "p90 (s)", "p99 (s)",
                  f"> {num(p['arrival_max_gap_s'])} s", f"> {num(p['staleness_s'])} s"],
                 [[name, num(v["n"]), num(v["median"]), num(v["p90"]), num(v["p99"]),
                   pct(v["over_arrival_gap"], 1), pct(v["over_staleness"], 1)]
                  for name, v in [("Todas", iv["overall"]), *[(f"Linha {k}", x) for k, x in iv["by_line"].items()]]])
    out += ["### 4.4 Relógios e campos vazios", "",
            f"- **No futuro:** relatos com `recorded_at` depois do pedido que os trouxe: {num(ts['future'])}.",
            "- **Para trás:** linhas com `recorded_at` anterior a um relato do mesmo autocarro já recebido: "
            + ", ".join(f"linha {k} {num(v)}" for k, v in ts["backwards"].items()) + "."]
    lag = ts["countdown_lag"]
    if lag:
        out.append(f"- **Countdown:** a resposta chega {num(lag['median'])} s depois do `timestamp` da TfL "
                   f"(mediana; p90 {num(lag['p90'])} s, máximo {_dur(lag['max'])}); previsões com "
                   f"`timeToStation` negativo: {num(ts['countdown_negative'])}.")
    out.append("")
    labels = {"recorded_at": "sem `recorded_at`", "vehicle_ref": "sem veículo", "latitude": "sem posição",
              "direction": "sem direção", "vehicle_journey_ref": "sem viagem",
              "origin_aimed_departure": "sem partida prevista"}
    nulls = ts["nulls"]
    fields = [f for f in NULL_FIELDS if any(f in v for v in nulls.values())]
    out += table(["Linha", "Linhas BODS", *[labels[f] for f in fields]],
                 [[ln, num(nulls[ln]["rows"]), *[pct(_share(nulls[ln][f], nulls[ln]["rows"]), 2) for f in fields]]
                  for ln in lines if ln in nulls])

    out += ["## 5. Matching e passagens", "", "### 5.1 Matching", ""]
    if m["window_to"] is None:
        out += [f"Sem matching da versão {m['matcher_version']}.", ""]
    else:
        out += [f"Versão {m['matcher_version']}; relatos distintos gravados até {_when(m['window_to'])} "
                f"(o último com matching); relatos depois: {num(m['after_window'])}. *Direção*: regra usada "
                "(a `DirectionRef` do BODS, o rumo do autocarro ou todas as direções).", ""]
        out += table(["Grupo", "Relatos", "Com matching", "Fora do percurso", "Direção do BODS",
                      "Pelo rumo", "Todas"],
                     [[name, num(v["reports"]), pct(v["share"], 1), pct(v["off_route"], 1),
                       pct(v["direction_ref"], 1), pct(v["bearing"], 1), pct(v["all"], 1)]
                      for name, v in [("Todas", m["overall"]), *[(f"Linha {k}", x) for k, x in m["by_line"].items()]]])
    out += ["### 5.2 Trajetórias e passagens", "",
            f"Reconstruídas em memória com `arrivals.py` {pa['arrivals_version']} a partir do matching. "
            "*Com passagens*: viagens com pelo menos uma passagem (as outras são quase todas autocarros "
            "parados num terminal). *Excluídos* (colunas 4 a 9): relatos tirados "
            "das trajetórias. *Cobertura das paragens*: passagens ÷ paragens entre o primeiro e o último "
            f"relato de cada viagem. *Intervalo > {num(p['arrival_max_gap_s'])} s*: passagens não interpoladas.", ""]
    groups = [("Todas", pa["overall"]), *[(f"Linha {k}", x) for k, x in pa["by_line"].items()]]
    out += table(["Grupo", "Viagens", "Com passagens", "Relatos nas trajetórias", "Fora do percurso",
                  "Para trás", "Rápidos demais", "Mesmo instante", "Noutro ramo", "Sem viagem"],
                 [[name, num(v.get("trips")), num(v.get("trips_with_passages")), num(v.get("track_reports")),
                   *[num(v.get(k)) for k in DROP_KEYS]] for name, v in groups])
    out += table(["Grupo", "Passagens", "Partidas", f"Intervalo > {num(p['arrival_max_gap_s'])} s",
                  "Cobertura das paragens", "Passagens por viagem com passagens (mediana)",
                  "Intervalo mediano (s)", "Intervalo p90 (s)"],
                 [[name, num(v.get("passages")), num(v.get("departures")), num(v.get("passages_gap_too_long")),
                   pct(v["stop_coverage"], 1), num(v["per_trip"]["median"]), num(v["gap_s"]["median"]),
                   num(v["gap_s"]["p90"])] for name, v in groups])

    out += ["## 6. Previsões Countdown emparelháveis", ""]
    if pair:
        out += [f"Para cada passagem observada desde {_when(pair['from'])}, a previsão Countdown mais recente "
                "para o mesmo veículo e paragem feita até à passagem (contrato §6). *≤ 300 s*: feita até "
                "300 s antes, como no backtest. *Erro*: |chegada prevista − passagem| dessa previsão, só "
                "como verificação; a comparação com o modelo é a da T18.", ""]
        out += table(["Grupo", "Passagens", "Com previsão ≤ 300 s", "Nos 30 min antes",
                      "Idade mediana (s)", "Erro mediano (s)"],
                     [[name, num(v["passages"]), pct(v["fresh"], 1), pct(v["within_30min"], 1),
                       num(v["median_age_s"]), num(v["last_abs_error_s"])]
                      for name, v in [("Todas", pair["overall"]), *[(f"Linha {k}", x) for k, x in pair["by_line"].items()]]])
    else:
        out += ["Sem passagens ou sem previsões Countdown para emparelhar.", ""]
    ids = r["countdown_ids"]
    if ids:
        out += ["As chaves juntam-se? `vehicleId` da TfL = `vehicle_ref` do BODS, por linha e dia (UTC); "
                "`naptanId` = código ATCO das paragens do percurso.", ""]
        out += table(["Linha", "Autocarros Countdown vistos no BODS", "Autocarros BODS vistos no Countdown",
                      "Paragens Countdown no percurso", "Paragens do percurso no Countdown"],
                     [[ln, f"{pct(v['countdown_in_bods'], 1)} de {num(v['countdown_vehicle_days'])}",
                       f"{pct(v['bods_in_countdown'], 1)} de {num(v['bods_vehicle_days'])}",
                       f"{pct(v['countdown_stops_on_route'], 1)} de {num(v['countdown_stops'])}",
                       f"{pct(v['route_stops_in_countdown'], 1)} de {num(v['route_stops'])}"]
                      for ln, v in ids.items()])

    out += ["## 7. Disrupções vistas", ""]
    if r["disruptions"]:
        out += table(["Linha", "Categoria", "Criada", "Vista de", "até", "Paragens", "Descrição"],
                     [[x["line"], _cell(x["category"], 20), _when(x["created"]), _when(x["first_seen"]),
                       _when(x["last_seen"]), num(x["affected_stops"]), _cell(x["description"])]
                      for x in r["disruptions"][:MAX_LISTED]], align="llrrrrl") + _more(r["disruptions"])
    else:
        out += ["Nenhuma.", ""]

    out += ["## 8. Snapshot", ""]
    if snap:
        out += [f"- **Ficheiro:** `{snap['path']}` ({num(snap['bytes'] / 1e6)} MB), cópia de "
                f"`{snap['source']}` feita em {_when(snap['taken_at'])} com a API de backup do SQLite "
                f"({num(snap['copy_s'], 1)} s).",
                f"- **SHA-256:** `{snap['sha256']}` (também em `{snap['sha256_file']}`).",
                f"- **Na cópia:** matcher {snap['matcher']['version']} em {num(snap['matcher']['new_reports'])} "
                f"relatos novos ({num(snap['matcher']['already_matched'])} já tinham matching); "
                f"`observed_arrivals` refeita ({num(snap['arrivals']['trips'])} viagens, "
                f"{num(snap['arrivals']['passages'])} passagens, {num(snap['arrivals']['departures'])} partidas).",
                "- **Uso:** só leitura daqui em diante (`features.py --db <snapshot> --no-match`, "
                "`backtest.py --db <snapshot>`, `coverage.py --db <snapshot>`), para o hash continuar "
                "a descrever os dados do treino final.", ""]
    else:
        out += ["Não feito nesta execução. No congelamento: `python Demo/coverage.py --snapshot "
                "C:\\IACD_data\\snapshots` (procedimento em `docs/cobertura_dados.md`).", ""]

    out += ["## 9. Limitações", "",
            "- **Base de dados.** Só a base do treino (recolha no anfitrião); a do Compose é outra.",
            "- **Horas.** Dias e horas de Londres; em dezembro iguais a UTC. O dia de um relato é o da "
            "primeira receção.",
            "- **Lacunas.** Um pedido falhado não deixa registo: as lacunas medem-se entre pedidos "
            "guardados. O Countdown só guarda respostas mais novas do que a anterior, por isso uma lacuna "
            "Countdown pode ser cache da TfL; os pedidos de disrupções mostram se o processo estava a correr.",
            "- **Viagens.** Contadas por `vehicle_journey_ref` + dia; os relatos sem viagem não contam.",
            "- **Countdown.** O emparelhamento verifica os dados; a comparação dos erros com o modelo é "
            "o backtest (T18).", ""]
    return "\n".join(out)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", type=Path, default=DB_PATH, help=f"SQLite database (default: {DB_PATH})")
    parser.add_argument("--line", default=None,
                        help="line(s), comma-separated (default: every line in route_stops)")
    parser.add_argument("--gap-s", type=float, default=BODS_GAP_S,
                        help="a longer interval between two BODS fetches is a gap")
    parser.add_argument("--countdown-gap-s", type=float, default=COUNTDOWN_GAP_S,
                        help="a longer interval between two new Countdown snapshots is a gap")
    parser.add_argument("--silence-min", type=float, default=SILENCE_MIN,
                        help="list the periods this long without a fresh report of a line")
    parser.add_argument("--snapshot", type=Path, metavar="DIR",
                        help="first copy --db into DIR (SQLite backup), match the copy, write its "
                             "SHA-256 and report on the copy")
    parser.add_argument("--out-dir", type=Path, default=DATA_DIR / "reports")
    parser.add_argument("--no-save", action="store_true", help="print the report only")
    args = parser.parse_args(argv)
    lines = [s.strip() for s in args.line.split(",") if s.strip()] if args.line else None

    started = time.monotonic()
    db, snap = args.db, None
    if args.snapshot is not None:
        db, snap = make_snapshot(args.db, args.snapshot, lines)
        print(f"Snapshot {db}: SHA-256 {snap['sha256']}")
    result = run(db, lines, args.gap_s, args.countdown_gap_s, args.silence_min, snap)
    markdown = report_markdown(result)
    print(markdown)
    if not args.no_save:
        md_path, json_path = save(result, markdown, args.out_dir, "coverage")
        print(f"Wrote {md_path} and {json_path.name}")
    print(f"Done in {time.monotonic() - started:.1f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
