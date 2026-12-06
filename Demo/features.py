"""
features.py — Features and ETA dataset (task T11).

One sample = (a distinct GPS report of a trip at cutoff t = recorded_at, a stop k further
along the same trip that the bus was observed to pass within the next --horizon-min
minutes). Target: eta_s = passed_at(k) − t (docs/data_contract.md §6 and §9).

Every feature uses only information available at t (contract §8):
  * the bus's own clean track up to t (arrivals.clean_track);
  * stop passages and segment traversals *known* by t. A passage is interpolated between
    two reports (arrivals.py), so it is known at the recorded_at of the later report,
    not at the passage time itself;
  * historical medians fitted on the training period only (class History).
build_dataset asserts, for every report, that the newest information used is not after t.

Chronological split at S (the 1 − test_frac quantile of the report times, or --split-at):
train = samples whose target passage is before S, test = samples with t ≥ S. Samples that
straddle S are dropped, so no training target lies in the test period. --test-frac 0 keeps
everything as training data: that is the History the live worker (T17) should use.

report_features / target_features are also what the worker will call, so training and
serving compute the features the same way. Column definitions: docs/dicionario_dados.md.

Run:
    python Demo/features.py --db C:\\IACD_data\\bus_data.db
    python Demo/features.py --db ... --split-at 2026-12-12T00:00:00Z
    python Demo/features.py --db ... --test-frac 0 --no-export     # checks only
Writes <IACD_DATA_DIR>/datasets/eta_<stamp>.csv.gz and history_<stamp>.json.
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import statistics
import sys
import time
from array import array
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

try:
    import arrivals
    import matcher
    from contract import DATA_DIR, DB_PATH, parse_utc
except ModuleNotFoundError:  # imported as Demo.features from the repository root
    from Demo import arrivals, matcher
    from Demo.contract import DATA_DIR, DB_PATH, parse_utc

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Stored in the history file. Change it when a feature definition changes.
FEATURES_VERSION = "t11.1"

LONDON = ZoneInfo("Europe/London")
HORIZON_MIN        = 30
SPEED_WINDOW_S     = 300.0    # avg_speed_kmh: last 5 min of the trip (contract §7, def. 4)
SPEED_MIN_SPAN_S   = 60.0     # ... and NaN with less history than this
OWN_DELAY_WINDOW_S = 600.0    # segment_delay_s: own segments completed in the last 10 min
AHEAD_MAX_AGE_S    = 1800.0   # ahead_delay_s: other buses' traversals ended in the last 30 min
HEADWAY_MAX_S      = 3600.0   # a "previous bus" more than 1 h earlier is no headway
MIN_CELL_N         = 3        # a (day type, hour) or hour median needs this many values
DEFAULT_SPEED_MPS  = 13 / 3.6 # before any traversal of a line is known (T07: median 13 km/h)

STRING_COLUMNS = ("trip_key", "vehicle_ref", "line_ref", "direction", "atco_code", "split")
FEATURE_COLUMNS = ("stops_ahead", "dist_to_stop_m", "progress", "hour", "day_type",
                   "avg_speed_kmh", "segment_delay_s", "headway_s", "headway_ratio",
                   "departure_delay_s", "hist_travel_s", "ahead_delay_s", "ahead_coverage")
CATEGORICAL_FEATURES = ("line_ref", "direction")
BASELINE_COLUMNS = ("countdown_eta_s", "countdown_age_s")
EXPORT_COLUMNS = ("observation_id", "trip_key", "vehicle_ref", "line_ref", "direction",
                  "branch_index", "stop_seq", "atco_code", "t", "passed_at", "split",
                  "eta_s", "target_gap_s", *FEATURE_COLUMNS, *BASELINE_COLUMNS)
INT_COLUMNS = ("observation_id", "branch_index", "stop_seq", "stops_ahead", "hour", "day_type")
NAN = math.nan


# --------------------------------------------------------------------------
# Time
# --------------------------------------------------------------------------
_HOUR_CACHE: dict[int, tuple[int, int]] = {}


def hour_day_type(t: float) -> tuple[int, int]:
    """Local London hour (0–23) and day type (0 weekday, 1 weekend) of an epoch time."""
    minute = int(t // 60)
    hit = _HOUR_CACHE.get(minute)
    if hit is None:
        d = datetime.fromtimestamp(minute * 60, LONDON)
        hit = _HOUR_CACHE[minute] = (d.hour, 1 if d.weekday() >= 5 else 0)
    return hit


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# Trips, passages and segment traversals
# --------------------------------------------------------------------------
@dataclass
class Passage:
    seq: int          # stop index in the branch
    t: float          # passed_at, epoch seconds
    known: float      # recorded_at of the report after the passage: when it is known
    gap_s: float


@dataclass
class Traversal:
    """One bus travelling one segment: consecutive passages of a trip at stops i and i+1."""
    key: tuple        # (line_ref, direction, from_atco, to_atco)
    start: float
    end: float
    known: float
    length_m: float
    trip: int         # TripData.uid
    hour: int         # local hour and day type at the start, for its own median
    day_type: int
    delay: float = NAN   # duration − historical median, set by Index.attach_history

    @property
    def duration(self) -> float:
        return self.end - self.start


@dataclass
class TripData:
    uid: int
    trip: arrivals.Trip
    pos: list[float]                 # stop positions on the route_arc_m scale
    times: list[float]               # clean track: recorded_at (epoch) ...
    arcs: list[float]                # ... and route_arc_m (never decreasing)
    obs_ids: list[int]
    passages: list[Passage]          # sorted by time (and so by stop)
    passage_t: list[float]
    departure: Optional[Passage]
    aimed_departure: Optional[float]
    traversals: list[Traversal] = field(default_factory=list)   # own, sorted by known
    traversal_known: list[float] = field(default_factory=list)

    @property
    def branch(self) -> matcher.PreparedBranch:
        return self.trip.branch

    @property
    def line_ref(self) -> str:
        return self.trip.line_ref

    @property
    def direction(self) -> str:
        return self.trip.branch.direction


def trip_data(uid: int, trip: arrivals.Trip, event_rows: list[dict],
              pos: Optional[list[float]] = None) -> TripData:
    """TripData from a Trip with a clean track and its arrivals.trip_events rows."""
    pos = pos if pos is not None else trip.branch.stop_positions_m
    time_of = {p.report.observation_id: p.report.t for p in trip.track}
    passages, departure = [], None
    for r in event_rows:
        p = Passage(r["stop_seq"], r["_t"], time_of[r["after_observation_id"]], r["gap_s"])
        if r["method"] == "departure":
            departure = p
        else:
            passages.append(p)
    passages.sort(key=lambda p: (p.t, p.seq))
    aimed = parse_utc(trip.origin_aimed_departure)
    td = TripData(uid, trip, pos,
                  [p.report.t for p in trip.track], [p.arc for p in trip.track],
                  [p.report.observation_id for p in trip.track],
                  passages, [p.t for p in passages], departure,
                  aimed.timestamp() if aimed else None)

    stops = trip.branch.stops
    by_seq = {p.seq: p for p in passages}
    for p in passages:
        q = by_seq.get(p.seq + 1)
        if q is None:
            continue
        a, b = stops[p.seq].atco_code, stops[q.seq].atco_code
        if not a or not b:
            continue
        hour, day_type = hour_day_type(p.t)
        td.traversals.append(Traversal((td.line_ref, td.direction, a, b), p.t, q.t,
                                       max(p.known, q.known), pos[p.seq + 1] - pos[p.seq],
                                       uid, hour, day_type))
    td.traversals.sort(key=lambda tr: tr.known)
    td.traversal_known = [tr.known for tr in td.traversals]
    return td


@dataclass
class StopPassage:
    t: float
    known: float
    trip: int


class Index:
    """Everything the features look up: per segment, traversals by known time; per stop,
    passages by time."""

    def __init__(self, trips: list[TripData]):
        self.trips = trips
        segments: dict[tuple, list[Traversal]] = defaultdict(list)
        stops: dict[tuple, list[StopPassage]] = defaultdict(list)
        for td in trips:
            for tr in td.traversals:
                segments[tr.key].append(tr)
            atcos = td.branch.stops
            for p in td.passages:
                atco = atcos[p.seq].atco_code
                if atco:
                    stops[(td.line_ref, td.direction, atco)].append(StopPassage(p.t, p.known, td.uid))
        self.segments = {k: sorted(v, key=lambda tr: tr.known) for k, v in segments.items()}
        self.segment_known = {k: [tr.known for tr in v] for k, v in self.segments.items()}
        self.stops = {k: sorted(v, key=lambda s: s.t) for k, v in stops.items()}
        self.stop_t = {k: [s.t for s in v] for k, v in self.stops.items()}

    def attach_history(self, history: "History") -> None:
        for travs in self.segments.values():
            for tr in travs:
                tr.delay = tr.duration - history.segment_median(tr.key, tr.day_type, tr.hour,
                                                                tr.length_m)

    def latest_traversal(self, key: tuple, t: float) -> Optional[Traversal]:
        """Most recently completed traversal of a segment known by t, ended ≤ 30 min ago."""
        known = self.segment_known.get(key)
        if not known:
            return None
        i = bisect.bisect_right(known, t) - 1
        if i < 0:
            return None
        tr = self.segments[key][i]
        return tr if tr.end >= t - AHEAD_MAX_AGE_S else None

    def previous_passage(self, key: tuple, before_t: float, t: float,
                         exclude_trip: int) -> Optional[StopPassage]:
        """Latest passage at a stop earlier than before_t, by another trip, known by t."""
        times = self.stop_t.get(key)
        if not times:
            return None
        i = bisect.bisect_left(times, before_t) - 1
        entries = self.stops[key]
        while i >= 0:
            s = entries[i]
            if before_t - s.t > HEADWAY_MAX_S:
                return None
            if s.trip != exclude_trip and s.known <= t:
                return s
            i -= 1
        return None


def build_index(trips: list[arrivals.Trip], events: dict) -> Index:
    positions: dict[int, list[float]] = {}   # stop_positions_m is computed on each call
    tds = []
    for trip in trips:
        pos = positions.setdefault(id(trip.branch), trip.branch.stop_positions_m)
        tds.append(trip_data(len(tds), trip, events.get((trip.key, trip.vehicle_ref), []), pos))
    return Index(tds)


# --------------------------------------------------------------------------
# Historical medians (training period only)
# --------------------------------------------------------------------------
def _summary(values: list[tuple[int, int, float]]) -> dict:
    """{'all': (median, n), 'hour': {h: (median, n)}, 'dh': {(day_type, h): (median, n)}}"""
    by_hour, by_dh = defaultdict(list), defaultdict(list)
    for day_type, hour, v in values:
        by_hour[hour].append(v)
        by_dh[(day_type, hour)].append(v)
    med = lambda vs: (float(statistics.median(vs)), len(vs))
    return {"all": med([v for _, _, v in values]),
            "hour": {h: med(vs) for h, vs in by_hour.items()},
            "dh": {k: med(vs) for k, vs in by_dh.items()}}


def _pick(entry: Optional[dict], day_type: int, hour: int) -> Optional[float]:
    if not entry:
        return None
    v = entry["dh"].get((day_type, hour))
    if v and v[1] >= MIN_CELL_N:
        return v[0]
    v = entry["hour"].get(hour)
    if v and v[1] >= MIN_CELL_N:
        return v[0]
    v = entry["all"]
    return v[0] if v[1] >= 1 else None


class History:
    """Median segment times and headways, with fallbacks:
    (day type, hour) → hour → all → (segments only) length ÷ median speed of the line."""

    def __init__(self, segments=None, headways=None, line_headways=None, speeds=None, meta=None):
        self.segments: dict[tuple, dict] = segments or {}
        self.headways: dict[tuple, dict] = headways or {}
        self.line_headways: dict[tuple, dict] = line_headways or {}
        self.speeds: dict[tuple, float] = speeds or {}     # (line, direction) → m/s
        self.meta: dict = meta or {}

    @classmethod
    def from_values(cls, segment_values: dict, headway_values: dict,
                    speed_values: dict) -> "History":
        line_values = defaultdict(list)
        for (line, direction, _), vals in headway_values.items():
            line_values[(line, direction)].extend(vals)
        return cls(
            {k: _summary(v) for k, v in segment_values.items() if v},
            {k: _summary(v) for k, v in headway_values.items() if v},
            {k: _summary(v) for k, v in line_values.items() if v},
            {k: float(statistics.median(v)) for k, v in speed_values.items() if v},
        )

    @classmethod
    def fit(cls, index: Index, before: float = math.inf) -> "History":
        """Fit on traversals and headways known before `before` (the split time)."""
        seg_vals, speed_vals, head_vals = defaultdict(list), defaultdict(list), defaultdict(list)
        for key, travs in index.segments.items():
            for tr in travs:
                if tr.known >= before:
                    break                       # sorted by known
                seg_vals[key].append((tr.day_type, tr.hour, tr.duration))
                if tr.duration > 0 and tr.length_m > 0:
                    speed_vals[key[:2]].append(tr.length_m / tr.duration)
        for key, entries in index.stops.items():
            for a, b in zip(entries, entries[1:]):
                gap = b.t - a.t
                if b.trip != a.trip and 0 < gap <= HEADWAY_MAX_S and max(a.known, b.known) < before:
                    hour, day_type = hour_day_type(b.t)
                    head_vals[key].append((day_type, hour, gap))
        return cls.from_values(seg_vals, head_vals, speed_vals)

    def segment_median(self, key: tuple, day_type: int, hour: int, length_m: float) -> float:
        m = _pick(self.segments.get(key), day_type, hour)
        if m is not None:
            return m
        return max(length_m, 0.0) / self.speeds.get(key[:2], DEFAULT_SPEED_MPS)

    def headway_median(self, key: tuple, day_type: int, hour: int) -> Optional[float]:
        m = _pick(self.headways.get(key), day_type, hour)
        return m if m is not None else _pick(self.line_headways.get(key[:2]), day_type, hour)

    # JSON: tuple keys become "a|b|c"; (day_type, hour) keys become "d|h".
    @staticmethod
    def _entry_json(e: dict) -> dict:
        return {"all": list(e["all"]), "hour": {str(h): list(v) for h, v in e["hour"].items()},
                "dh": {f"{d}|{h}": list(v) for (d, h), v in e["dh"].items()}}

    @staticmethod
    def _entry_from(e: dict) -> dict:
        return {"all": tuple(e["all"]), "hour": {int(h): tuple(v) for h, v in e["hour"].items()},
                "dh": {tuple(int(x) for x in k.split("|")): tuple(v) for k, v in e["dh"].items()}}

    def to_json(self) -> dict:
        j = lambda d: {"|".join(k): self._entry_json(v) for k, v in d.items()}
        return {"meta": self.meta, "segments": j(self.segments), "headways": j(self.headways),
                "line_headways": j(self.line_headways),
                "speeds_mps": {"|".join(k): v for k, v in self.speeds.items()}}

    @classmethod
    def from_json(cls, data: dict) -> "History":
        f = lambda d: {tuple(k.split("|")): cls._entry_from(v) for k, v in d.items()}
        return cls(f(data["segments"]), f(data["headways"]), f(data["line_headways"]),
                   {tuple(k.split("|")): v for k, v in data["speeds_mps"].items()},
                   data.get("meta", {}))


# --------------------------------------------------------------------------
# Features of one report, then of one target stop
# --------------------------------------------------------------------------
@dataclass
class FeatureContext:
    index: Index
    history: History


@dataclass
class ReportFeatures:
    td: TripData
    j: int                   # track point
    t: float
    arc: float
    next_idx: int            # first stop still ahead
    values: dict             # report-level features
    cum_median: list[float]  # [k − next_idx]: Σ median segment time up to stop k
    cum_delay: list[float]   # same for the latest delay of other buses (0 if unobserved)
    cum_observed: list[int]  # segments with an observed delay
    max_known: float         # newest information used: must not be after t


def report_features(ctx: FeatureContext, td: TripData, j: int,
                    last_seq: Optional[int] = None) -> Optional[ReportFeatures]:
    """Features of track point j of a trip, for stops up to last_seq (default: all ahead).
    None when the bus is not between two stops of its branch."""
    t, arc, pos = td.times[j], td.arcs[j], td.pos
    n = len(pos)
    next_idx = bisect.bisect_right(pos, arc)
    if next_idx == 0 or next_idx >= n:
        return None
    hour, day_type = hour_day_type(t)
    hist, index = ctx.history, ctx.index
    max_known = t

    # avg_speed_kmh: own track over the last 5 min (all points are ≤ t)
    lo = bisect.bisect_left(td.times, t - SPEED_WINDOW_S, 0, j + 1)
    span = t - td.times[lo]
    avg_speed = (arc - td.arcs[lo]) / span * 3.6 if span >= SPEED_MIN_SPAN_S else NAN

    # segment_delay_s: own segments completed in the last 10 min and known by t
    own, i = [], bisect.bisect_right(td.traversal_known, t) - 1
    while i >= 0 and td.traversals[i].known >= t - OWN_DELAY_WINDOW_S:
        tr = td.traversals[i]
        if tr.end >= t - OWN_DELAY_WINDOW_S:
            own.append(tr.delay)
            max_known = max(max_known, tr.known)
        i -= 1
    segment_delay = float(sum(own)) if own else NAN

    # headway at the last stop the bus passed (own passage known by t)
    headway = ratio = NAN
    k = bisect.bisect_right(td.passage_t, t) - 1
    while k >= 0 and (td.passages[k].known > t or td.passages[k].seq >= next_idx):
        k -= 1
    if k >= 0:
        last = td.passages[k]
        atco = td.branch.stops[last.seq].atco_code
        key = (td.line_ref, td.direction, atco)
        prev = index.previous_passage(key, last.t, t, td.uid) if atco else None
        if prev is not None:
            headway = last.t - prev.t
            max_known = max(max_known, last.known, prev.known)
            h, d = hour_day_type(last.t)
            median = hist.headway_median(key, d, h)
            ratio = headway / median if median else NAN

    # departure_delay_s: own observed departure, if known by t
    dep = td.departure
    departure_delay = NAN
    if dep is not None and dep.known <= t and td.aimed_departure is not None:
        departure_delay = dep.t - td.aimed_departure
        max_known = max(max_known, dep.known)

    # Cumulative median time and current delay of the segments ahead
    stops = td.branch.stops
    last_seq = n - 1 if last_seq is None else min(last_seq, n - 1)
    cum_median, cum_delay, cum_observed = [], [], []
    med_sum = delay_sum = 0.0
    observed = 0
    for s in range(next_idx - 1, last_seq):
        length = pos[s + 1] - pos[s]
        if s == next_idx - 1:   # the segment the bus is on: only the part still ahead
            w = (pos[next_idx] - arc) / length if length > 0 else 0.0
        else:
            w = 1.0
        key = (td.line_ref, td.direction, stops[s].atco_code, stops[s + 1].atco_code)
        med_sum += w * hist.segment_median(key, day_type, hour, length)
        tr = index.latest_traversal(key, t)
        if tr is not None and tr.trip != td.uid:
            delay_sum += w * tr.delay
            observed += 1
            max_known = max(max_known, tr.known)
        cum_median.append(med_sum)
        cum_delay.append(delay_sum)
        cum_observed.append(observed)

    values = {
        "line_ref": td.line_ref, "direction": td.direction,
        "progress": arc / pos[-1] if pos[-1] > 0 else NAN,
        "hour": hour, "day_type": day_type,
        "avg_speed_kmh": avg_speed, "segment_delay_s": segment_delay,
        "headway_s": headway, "headway_ratio": ratio, "departure_delay_s": departure_delay,
    }
    return ReportFeatures(td, j, t, arc, next_idx, values, cum_median, cum_delay,
                          cum_observed, max_known)


def target_features(rf: ReportFeatures, k: int) -> dict:
    """Features for stop k (k ≥ rf.next_idx) of the report's branch."""
    m = k - rf.next_idx
    return {
        "stops_ahead": m + 1,
        "dist_to_stop_m": rf.td.pos[k] - rf.arc,
        "hist_travel_s": rf.cum_median[m],
        "ahead_delay_s": rf.cum_delay[m],
        "ahead_coverage": rf.cum_observed[m] / (m + 1),
    }


# --------------------------------------------------------------------------
# Dataset
# --------------------------------------------------------------------------
class _Columns:
    """Column store for millions of rows: numbers in array('d'), strings as int codes."""

    def __init__(self):
        self.num = {c: array("d") for c in EXPORT_COLUMNS
                    if c not in STRING_COLUMNS and c not in BASELINE_COLUMNS}
        self.codes = {c: array("i") for c in STRING_COLUMNS}
        self.cats: dict[str, dict] = {c: {} for c in STRING_COLUMNS}

    def add(self, row: dict) -> None:
        for c, a in self.num.items():
            a.append(row[c])
        for c, a in self.codes.items():
            d, v = self.cats[c], row[c]
            code = d.get(v)
            if code is None:
                code = d[v] = len(d)
            a.append(code)

    def __len__(self) -> int:
        return len(self.num["t"])

    def frame(self) -> pd.DataFrame:
        data = {}
        for c in EXPORT_COLUMNS:
            if c in self.codes:
                data[c] = pd.Categorical.from_codes(np.frombuffer(self.codes[c], dtype=np.int32),
                                                    categories=list(self.cats[c]))
            elif c in self.num:
                col = np.frombuffer(self.num[c], dtype=np.float64)
                data[c] = col.astype(np.int64) if c in INT_COLUMNS else col
            else:
                data[c] = np.full(len(self), NAN)
        return pd.DataFrame(data)


def split_time(index: Index, test_frac: float, split_at: Optional[str]) -> float:
    if split_at:
        dt = parse_utc(split_at)
        if dt is None:
            raise SystemExit(f"ERROR: --split-at is not an ISO 8601 time: {split_at!r}")
        return dt.timestamp()
    if test_frac <= 0:
        return math.inf
    times = np.fromiter((t for td in index.trips for t in td.times), dtype=np.float64)
    return float(np.quantile(times, 1 - test_frac)) if len(times) else math.inf


def build_dataset(conn, lines: Optional[list[str]] = None, horizon_min: float = HORIZON_MIN,
                  test_frac: float = 0.3, split_at: Optional[str] = None,
                  countdown: bool = True) -> tuple[pd.DataFrame, History, dict]:
    """Samples of every distinct report in vehicle_matches (run the matcher first)."""
    topology = matcher.load_topology_from_db(conn, lines)
    lines = sorted(topology, key=matcher._line_key)
    stats: Counter = Counter()
    trips = arrivals.load_trips(conn, topology, lines, stats)
    events = {(t.key, t.vehicle_ref): arrivals.trip_events(t, stats) for t in trips}
    index = build_index(trips, events)

    s_time = split_time(index, test_frac, split_at)
    history = History.fit(index, before=s_time)
    index.attach_history(history)
    ctx = FeatureContext(index, history)
    horizon_s = horizon_min * 60

    cols = _Columns()
    for td in index.trips:
        trip = td.trip
        for j, t in enumerate(td.times):
            lo = bisect.bisect_right(td.passage_t, t)
            hi = bisect.bisect_right(td.passage_t, t + horizon_s)
            targets = td.passages[lo:hi]
            if not targets:
                continue
            rf = report_features(ctx, td, j, last_seq=max(p.seq for p in targets))
            if rf is None:
                stats["reports_not_between_stops"] += 1
                continue
            # No leakage: nothing used was known after t, and the targets were not known.
            assert rf.max_known <= t + 1e-6, (trip.key, j, rf.max_known - t)
            stats["reports"] += 1
            for p in targets:
                assert p.t > t and p.known > t
                if p.seq < rf.next_idx:
                    stats["targets_behind_bus"] += 1
                    continue
                if t >= s_time:
                    split = "test"
                elif p.t < s_time:
                    split = "train"
                else:
                    stats["samples_straddling_split"] += 1
                    continue
                cols.add({
                    "observation_id": td.obs_ids[j], "trip_key": trip.key,
                    "vehicle_ref": trip.vehicle_ref, "branch_index": td.branch.branch_index,
                    "stop_seq": p.seq, "atco_code": td.branch.stops[p.seq].atco_code or "",
                    "t": t, "passed_at": p.t, "split": split,
                    "eta_s": p.t - t, "target_gap_s": p.gap_s,
                    **rf.values, **target_features(rf, p.seq),
                })

    df = cols.frame()
    if countdown and len(df):
        add_countdown(conn, df, lines)
    stats.update({"trips": len(index.trips), "samples": len(df)})
    meta = {
        "features_version": FEATURES_VERSION,
        "matcher_version": matcher.MATCHER_VERSION,
        "arrivals_version": arrivals.ARRIVALS_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "lines": lines, "horizon_min": horizon_min,
        "split_at": None if math.isinf(s_time) else _iso(s_time),
        "test_frac": test_frac if not split_at else None,
        "data_from": _iso(float(df["t"].min())) if len(df) else None,
        "data_to": _iso(float(df["t"].max())) if len(df) else None,
        "stats": dict(stats),
    }
    history.meta = meta
    return df, history, meta


def add_countdown(conn, df: pd.DataFrame, lines: list[str]) -> None:
    """countdown_eta_s / countdown_age_s: the Countdown row with the same vehicle and stop
    and the largest tfl_timestamp ≤ t (contract §6). One day at a time."""
    if not matcher._table_exists(conn, "countdown_predictions"):
        return
    eta = np.full(len(df), NAN)
    age = np.full(len(df), NAN)
    day = (df["t"].to_numpy() // 86400).astype(np.int64)
    in_lines = ",".join("?" * len(lines))
    for d in np.unique(day):
        rows = np.flatnonzero(day == d)
        lo, hi = _iso(d * 86400 - 3600), _iso((d + 1) * 86400)
        cd = pd.DataFrame(conn.execute(
            f"""SELECT vehicle_ref, atco_code,
                       CAST(strftime('%s', tfl_timestamp) AS REAL) AS tfl_s,
                       CAST(strftime('%s', expected_arrival) AS REAL) AS expected_s
                  FROM countdown_predictions
                 WHERE line_ref IN ({in_lines}) AND tfl_timestamp >= ? AND tfl_timestamp < ?
                   AND vehicle_ref IS NOT NULL AND atco_code IS NOT NULL""",
            (*lines, lo, hi)).fetchall(), columns=["vehicle_ref", "atco_code", "tfl_s", "expected_s"])
        if cd.empty:
            continue
        cd = cd.dropna().sort_values("tfl_s")
        cd["vehicle_ref"] = cd["vehicle_ref"].astype(str)
        cd["atco_code"] = cd["atco_code"].astype(str)
        sub = pd.DataFrame({"row": rows, "t": df["t"].to_numpy()[rows],
                            "vehicle_ref": df["vehicle_ref"].to_numpy()[rows].astype(str),
                            "atco_code": df["atco_code"].to_numpy()[rows].astype(str)})
        m = pd.merge_asof(sub.sort_values("t"), cd, left_on="t", right_on="tfl_s",
                          by=["vehicle_ref", "atco_code"], direction="backward")
        r = m["row"].to_numpy()
        eta[r] = (m["expected_s"] - m["t"]).to_numpy()
        age[r] = (m["t"] - m["tfl_s"]).to_numpy()
    df["countdown_eta_s"] = eta
    df["countdown_age_s"] = age


# --------------------------------------------------------------------------
# Checks and export
# --------------------------------------------------------------------------
def checks(df: pd.DataFrame, meta: dict) -> list[str]:
    s = meta["stats"]
    out = [f"{s.get('trips', 0)} trips, {s.get('reports', 0)} reports → {len(df)} samples "
           f"(horizon {meta['horizon_min']} min); split at {meta['split_at'] or '— (all train)'}; "
           f"{s.get('samples_straddling_split', 0)} samples straddling the split dropped; "
           f"leakage check passed on {s.get('reports', 0)} reports"]
    if not len(df):
        return out
    counts = df.groupby(["split", "line_ref"], observed=True).size()
    out.append("Samples by split and line: " + ", ".join(
        f"{sp}/{ln} {n}" for (sp, ln), n in counts.items()))
    nan = df[list(FEATURE_COLUMNS)].isna().mean()
    out.append("NaN share: " + (", ".join(f"{c} {v:.0%}" for c, v in nan.items() if v > 0) or "none"))
    q = df["eta_s"].quantile([.1, .5, .9])
    out.append(f"eta_s: p10 {q[.1]:.0f} s, median {q[.5]:.0f} s, p90 {q[.9]:.0f} s")
    ev = df[df["split"] == "test"]
    label = "test"
    if ev.empty:
        ev, label = df, "all (no test split)"
    err = lambda pred: (pred - ev["eta_s"]).abs()
    out.append(f"Sanity MAE on {label} ({len(ev)} samples): "
               f"hist_travel_s {err(ev['hist_travel_s']).mean():.0f} s, "
               f"hist_travel_s + ahead_delay_s {err(ev['hist_travel_s'] + ev['ahead_delay_s']).mean():.0f} s")
    has_cd = ev["countdown_eta_s"].notna()
    if has_cd.any():
        out.append(f"  on the {has_cd.sum()} with a Countdown prediction "
                   f"(median age {ev.loc[has_cd, 'countdown_age_s'].median():.0f} s): "
                   f"Countdown {err(ev['countdown_eta_s'])[has_cd].mean():.0f} s, "
                   f"hist_travel_s {err(ev['hist_travel_s'])[has_cd].mean():.0f} s")
    return out


def export(df: pd.DataFrame, history: History, out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%MZ")
    data_path = out_dir / f"eta_{stamp}.csv.gz"
    hist_path = out_dir / f"history_{stamp}.json"
    out = df.copy()
    for c in ("t", "passed_at"):
        out[c] = pd.to_datetime(out[c], unit="s", utc=True).dt.strftime("%Y-%m-%dT%H:%M:%S+00:00")
    out.to_csv(data_path, index=False, float_format="%.2f", compression="gzip")
    history.meta = {**history.meta, "dataset_file": data_path.name}
    hist_path.write_text(json.dumps(history.to_json(), ensure_ascii=False, indent=1), encoding="utf-8")
    return data_path, hist_path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", type=Path, default=DB_PATH, help=f"SQLite database (default: {DB_PATH})")
    parser.add_argument("--line", default=None, help="line(s), comma-separated (default: all)")
    parser.add_argument("--horizon-min", type=float, default=HORIZON_MIN)
    split = parser.add_mutually_exclusive_group()
    split.add_argument("--test-frac", type=float, default=0.3,
                       help="share of the time span used as test (default 0.3; 0 = all train)")
    split.add_argument("--split-at", default=None, help="split time, ISO 8601 UTC")
    parser.add_argument("--no-match", action="store_true",
                        help="don't run matcher.py --historical for new reports first")
    parser.add_argument("--no-countdown", action="store_true", help="skip the Countdown columns")
    parser.add_argument("--no-export", action="store_true", help="print the checks only")
    parser.add_argument("--out-dir", type=Path, default=DATA_DIR / "datasets")
    args = parser.parse_args(argv)
    lines = [s.strip() for s in args.line.split(",") if s.strip()] if args.line else None

    started = time.monotonic()
    conn = matcher._connect(args.db, readonly=args.no_match)
    try:
        if not args.no_match:
            topology = matcher.load_topology_from_db(conn, lines)
            m = matcher.run_historical(conn, topology, sorted(topology, key=matcher._line_key))
            print(f"Matcher {matcher.MATCHER_VERSION}: {m['to_match']} new reports, "
                  f"{m['stats'].matched} matched")
        df, history, meta = build_dataset(conn, lines, args.horizon_min, args.test_frac,
                                          args.split_at, countdown=not args.no_countdown)
    finally:
        conn.close()
    print(f"Database: {args.db} | features {FEATURES_VERSION} | "
          f"built in {time.monotonic() - started:.1f} s")
    for line in checks(df, meta):
        print(line)
    if not args.no_export and len(df):
        data_path, hist_path = export(df, history, args.out_dir)
        print(f"Wrote {data_path} ({data_path.stat().st_size / 1e6:.1f} MB) and {hist_path.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
