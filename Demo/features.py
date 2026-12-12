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
  * historical medians fitted on the training period only (class History), without the
    sample's own service day for a training sample (below).
build_dataset asserts, for every report, that the newest information used is not after t.

Chronological split at S (the 1 − test_frac quantile of the report times, or --split-at):
train = samples whose target passage is before S, test = samples with t ≥ S. Samples that
straddle S are dropped, so no training target lies in the test period. --test-frac 0 keeps
everything as training data: that is the History the live worker (T17) should use.

Medians (t11.2): the saved History is fitted on everything known before S; the test samples
and the worker use it. A training report (t < S) is measured against the History fitted
without its own service day (04:00–04:00 London), so that its own trip and the buses around
it are not in its medians, as for a live report. This covers hist_travel_s, the segment
delays (segment_delay_s, ahead_delay_s), headway_ratio and the risk label.
--in-sample-medians gives the t11.1 behaviour, for comparison only.

The same run builds the delay-risk dataset (T13): one sample per report, with the features
of risk_features and the label of risk_label (contract §7, definition 5): the bus's own
delay over the next 15 min, against the same medians, is above 120 s. delay_onset_s says
when that delay passed 120 s; only the backtest (T18) uses it.

report_features / target_features / risk_features are also what the worker will call, so
training and serving compute the features the same way. Column definitions:
docs/dicionario_dados.md.

Run:
    python Demo/features.py --db C:\\IACD_data\\bus_data.db
    python Demo/features.py --db ... --split-at 2026-12-12T00:00:00Z
    python Demo/features.py --db ... --test-frac 0 --no-export     # checks only
Writes <IACD_DATA_DIR>/datasets/eta_<stamp>.csv.gz, risk_<stamp>.csv.gz and history_<stamp>.json.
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
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

try:
    import arrivals
    import matcher
    from contract import (ARRIVAL_MAX_GAP_S, DATA_DIR, DB_PATH, DELAY_EVENT_HORIZON_MIN,
                          DELAY_EVENT_THRESHOLD_S, parse_utc)
except ModuleNotFoundError:  # imported as Demo.features from the repository root
    from Demo import arrivals, matcher
    from Demo.contract import (ARRIVAL_MAX_GAP_S, DATA_DIR, DB_PATH, DELAY_EVENT_HORIZON_MIN,
                               DELAY_EVENT_THRESHOLD_S, parse_utc)

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Stored in the history file. Change it when a feature definition changes.
FEATURES_VERSION = "t11.2"

LONDON = ZoneInfo("Europe/London")
SERVICE_DAY_START_H = 4       # a service day runs 04:00–04:00 London (t11.2 medians)
HORIZON_MIN        = 30
SPEED_WINDOW_S     = 300.0    # avg_speed_kmh: last 5 min of the trip (contract §7, def. 4)
SPEED_MIN_SPAN_S   = 60.0     # ... and NaN with less history than this
OWN_DELAY_WINDOW_S = 600.0    # segment_delay_s: own segments completed in the last 10 min
AHEAD_MAX_AGE_S    = 1800.0   # ahead_delay_s: other buses' traversals ended in the last 30 min
HEADWAY_MAX_S      = 3600.0   # a "previous bus" more than 1 h earlier is no headway
MIN_CELL_N         = 3        # a (day type, hour) or hour median needs this many values
MIN_DAY_REPORTS    = 1000     # a training service day counts for the days check (~20 min of 3 lines)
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

# Delay-risk samples (T13): one per report. Stored in the history file as risk_version.
RISK_VERSION = "t13.1"
RISK_HORIZON_S = DELAY_EVENT_HORIZON_MIN * 60.0
ROUTE_END_TOL_M = 200.0       # a track ending this close to the last stop finished its route ...
ROUTE_END_ARC_TOL_M = 30.0    # ... at its first report this close to its final position
RISK_REPORT_FEATURES = ("progress", "hour", "day_type", "avg_speed_kmh", "segment_delay_s",
                        "headway_s", "headway_ratio", "departure_delay_s")
RISK_FEATURE_COLUMNS = (*RISK_REPORT_FEATURES, "window_median_s", "window_stops",
                        "ahead_delay_window_s", "ahead_coverage_window")
RISK_STRING_COLUMNS = ("trip_key", "vehicle_ref", "line_ref", "direction", "split")
RISK_EXPORT_COLUMNS = ("observation_id", "trip_key", "vehicle_ref", "line_ref", "direction",
                       "branch_index", "t", "window_end", "split", "window_s", "future_delay_s",
                       "delay_onset_s", "delay_event", *RISK_FEATURE_COLUMNS)
RISK_INT_COLUMNS = ("observation_id", "branch_index", "hour", "day_type", "window_stops",
                    "delay_event")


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


_DAY_CACHE: dict[int, int] = {}


def service_day(t: float) -> int:
    """Service day of an epoch time, as a date ordinal: the London date of the local time
    minus SERVICE_DAY_START_H. Lines 38 and 73 do not run ~01:45–04:45, so few trips cross
    it. London's UTC offset is a whole number of hours: constant within a UTC hour."""
    h = int(t // 3600)
    day = _DAY_CACHE.get(h)
    if day is None:
        local = datetime.fromtimestamp(h * 3600, LONDON) - timedelta(hours=SERVICE_DAY_START_H)
        day = _DAY_CACHE[h] = local.date().toordinal()
    return day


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
    day: int          # service day of the start (service_day)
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
                                       uid, hour, day_type, service_day(p.t)))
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

    def attach_history(self, history: "History", by_day: Optional[dict[int, "History"]] = None,
                       before: float = math.inf) -> None:
        """tr.delay = duration − median. With by_day (t11.2), a traversal known before
        `before` (the training period) is measured against by_day[its service day], the
        medians without that day; the others against history."""
        for travs in self.segments.values():
            for tr in travs:
                h = by_day[tr.day] if by_day is not None and tr.known < before else history
                tr.delay = tr.duration - h.segment_median(tr.key, tr.day_type, tr.hour, tr.length_m)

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
    def fit(cls, index: Index, before: float = math.inf,
            exclude_day: Optional[int] = None) -> "History":
        """Fit on traversals and headways known before `before` (the split time), leaving
        out the service day exclude_day if given (t11.2: the medians of that day's training
        samples)."""
        seg_vals, speed_vals, head_vals = defaultdict(list), defaultdict(list), defaultdict(list)
        for key, travs in index.segments.items():
            for tr in travs:
                if tr.known >= before:
                    break                       # sorted by known
                if tr.day == exclude_day:
                    continue
                seg_vals[key].append((tr.day_type, tr.hour, tr.duration))
                if tr.duration > 0 and tr.length_m > 0:
                    speed_vals[key[:2]].append(tr.length_m / tr.duration)
        for key, entries in index.stops.items():
            for a, b in zip(entries, entries[1:]):
                gap = b.t - a.t
                if b.trip != a.trip and 0 < gap <= HEADWAY_MAX_S and max(a.known, b.known) < before:
                    if exclude_day is not None and service_day(b.t) == exclude_day:
                        continue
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
# Delay risk (T13): features and label of one report
# --------------------------------------------------------------------------
def risk_features(rf: ReportFeatures, horizon_s: float = RISK_HORIZON_S) -> dict:
    """Risk-model features of a report: the report-level values and the road the bus should
    cover within horizon_s by the medians. rf must cover every stop ahead (report_features
    with last_seq=None), so that cum_median[-1] is the median time to the end of the route."""
    cm = rf.cum_median
    m = bisect.bisect_right(cm, horizon_s) - 1     # last stop ahead reached within horizon_s
    return {
        "line_ref": rf.values["line_ref"], "direction": rf.values["direction"],
        **{c: rf.values[c] for c in RISK_REPORT_FEATURES},
        "window_median_s": min(horizon_s, cm[-1]) if cm else 0.0,
        "window_stops": m + 1,
        "ahead_delay_window_s": rf.cum_delay[m] if m >= 0 else 0.0,
        "ahead_coverage_window": rf.cum_observed[m] / (m + 1) if m >= 0 else NAN,
    }


def route_end(td: TripData) -> Optional[tuple[float, float]]:
    """(time, route_arc_m) at which the trip reached the end of its route, or None.

    arrivals.py rarely interpolates a passage at the last stop: the track stops at or just
    before it. So a track whose last report is within ROUTE_END_TOL_M of the last stop
    finished its route, at its first report within ROUTE_END_ARC_TOL_M of that final
    position. The reports after it (the layover at the stand) are not travel."""
    if not td.times or td.pos[-1] - td.arcs[-1] > ROUTE_END_TOL_M:
        return None
    i = bisect.bisect_left(td.arcs, td.arcs[-1] - ROUTE_END_ARC_TOL_M)   # arcs never decrease
    return td.times[i], td.arcs[i]


def median_time_to(rf: ReportFeatures, arc_end: float) -> float:
    """Median time from the report's position to arc_end on the same branch, with partial
    segments at both ends (as hist_travel_s). rf must cover the stops up to arc_end."""
    pos, n0 = rf.td.pos, rf.next_idx
    if arc_end <= rf.arc:
        return 0.0
    if arc_end <= pos[n0]:
        span = pos[n0] - rf.arc
        return rf.cum_median[0] * (arc_end - rf.arc) / span if span > 0 else 0.0
    k = min(bisect.bisect_right(pos, arc_end) - 1, n0 + len(rf.cum_median) - 1)
    total = rf.cum_median[k - n0]
    if k + 1 < len(pos) and k + 1 - n0 < len(rf.cum_median) and pos[k + 1] > pos[k]:
        segment = rf.cum_median[k + 1 - n0] - total
        total += segment * min(1.0, (arc_end - pos[k]) / (pos[k + 1] - pos[k]))
    return total


def risk_label(rf: ReportFeatures, end: Optional[tuple[float, float]],
               horizon_s: float = RISK_HORIZON_S,
               stats: Optional[Counter] = None) -> Optional[tuple[float, float]]:
    """(window_end, future_delay_s) of a report, or None when its window is not observed.

    Contract §7, definition 5, made operational (docs/modelos.md §2): the window is
    (t, t + horizon_s], cut at the route end (route_end); future_delay_s = time taken −
    median time to cover the same stretch. Not observed: the track ends before the window
    without reaching the route end, or the reports around the window end are more than
    ARRIVAL_MAX_GAP_S apart. Uses the future of the trip: a label, never a feature."""
    def drop(reason: str) -> None:
        if stats is not None:
            stats[reason] += 1
        return None

    td, t = rf.td, rf.t
    w_end = t + horizon_s
    if end is not None and end[0] <= w_end:
        if end[0] <= t:
            return drop("risk_after_route_end")
        w_end, arc_end = end
    else:
        times = td.times
        if times[-1] < w_end:
            return drop("risk_censored")
        b = bisect.bisect_left(times, w_end)
        if times[b] == w_end:
            arc_end = td.arcs[b]
        else:
            a = b - 1
            if times[b] - times[a] > ARRIVAL_MAX_GAP_S:
                return drop("risk_gap")
            w = (w_end - times[a]) / (times[b] - times[a])
            arc_end = td.arcs[a] + w * (td.arcs[b] - td.arcs[a])
    return w_end, (w_end - t) - median_time_to(rf, arc_end)


def delay_onset(rf: ReportFeatures, w_end: float, delay_end: float,
                threshold: float = DELAY_EVENT_THRESHOLD_S) -> float:
    """Seconds after t at which the bus's delay over its risk window first exceeds
    threshold, or NaN if it never does (delay_onset_s, used by the backtest's alert lead
    time, T18). The delay so far at a later report b of the window is
    (times[b] − t) − median_time_to(arcs[b]); the window end (w_end, delay_end) of
    risk_label is the last point, so every delay_event = 1 sample has an onset. Linear
    interpolation between the last point at or below threshold and the first above it,
    starting from (t, 0). Uses the future of the trip: a label column, never a feature."""
    td, t = rf.td, rf.t
    prev_t, prev_c = t, 0.0
    lo = bisect.bisect_right(td.times, t)
    hi = bisect.bisect_left(td.times, w_end)
    points = [(td.times[b], (td.times[b] - t) - median_time_to(rf, td.arcs[b]))
              for b in range(lo, hi)]
    points.append((w_end, delay_end))
    for pt, c in points:
        if c > threshold:
            w = (threshold - prev_c) / (c - prev_c) if c > prev_c else 1.0
            return prev_t + w * (pt - prev_t) - t
        prev_t, prev_c = pt, c
    return NAN


# --------------------------------------------------------------------------
# Dataset
# --------------------------------------------------------------------------
class _Columns:
    """Column store for millions of rows: numbers in array('d'), strings as int codes."""

    def __init__(self, columns=EXPORT_COLUMNS, strings=STRING_COLUMNS,
                 filled_later=BASELINE_COLUMNS, ints=INT_COLUMNS):
        self.columns, self.ints = columns, ints
        self.num = {c: array("d") for c in columns if c not in strings and c not in filled_later}
        self.codes = {c: array("i") for c in strings}
        self.cats: dict[str, dict] = {c: {} for c in strings}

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
        for c in self.columns:
            if c in self.codes:
                data[c] = pd.Categorical.from_codes(np.frombuffer(self.codes[c], dtype=np.int32),
                                                    categories=list(self.cats[c]))
            elif c in self.num:
                col = np.frombuffer(self.num[c], dtype=np.float64)
                data[c] = col.astype(np.int64) if c in self.ints else col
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
                  countdown: bool = True,
                  in_sample_medians: bool = False) -> tuple[pd.DataFrame, History, dict]:
    """ETA samples only: see build_datasets."""
    df, _, history, meta = build_datasets(conn, lines, horizon_min, test_frac, split_at, countdown,
                                          in_sample_medians)
    return df, history, meta


def build_datasets(conn, lines: Optional[list[str]] = None, horizon_min: float = HORIZON_MIN,
                   test_frac: float = 0.3, split_at: Optional[str] = None,
                   countdown: bool = True, in_sample_medians: bool = False
                   ) -> tuple[pd.DataFrame, pd.DataFrame, History, dict]:
    """ETA and delay-risk samples of every distinct report in vehicle_matches (run the
    matcher first), with one split time. The returned History is fitted on the training
    period; test reports use it, training reports the History without their own service
    day (t11.2). in_sample_medians=True: every report uses the returned History (t11.1,
    for comparison only)."""
    topology = matcher.load_topology_from_db(conn, lines)
    lines = sorted(topology, key=matcher._line_key)
    stats: Counter = Counter()
    trips = arrivals.load_trips(conn, topology, lines, stats)
    events = {(t.key, t.vehicle_ref): arrivals.trip_events(t, stats) for t in trips}
    index = build_index(trips, events)

    s_time = split_time(index, test_frac, split_at)
    history = History.fit(index, before=s_time)
    day_reports = Counter(service_day(t) for td in index.trips for t in td.times if t < s_time)
    train_days = sorted({tr.day for travs in index.segments.values() for tr in travs
                         if tr.known < s_time} | set(day_reports))
    by_day = (None if in_sample_medians else
              {d: History.fit(index, before=s_time, exclude_day=d) for d in train_days})
    index.attach_history(history, by_day, before=s_time)
    ctx = FeatureContext(index, history)
    day_ctx = {d: FeatureContext(index, h) for d, h in (by_day or {}).items()}
    horizon_s = horizon_min * 60

    cols = _Columns()
    risk_cols = _Columns(RISK_EXPORT_COLUMNS, RISK_STRING_COLUMNS, (), RISK_INT_COLUMNS)
    for td in index.trips:
        trip = td.trip
        end = route_end(td)
        for j, t in enumerate(td.times):
            lo = bisect.bisect_right(td.passage_t, t)
            hi = bisect.bisect_right(td.passage_t, t + horizon_s)
            targets = td.passages[lo:hi]
            c = day_ctx[service_day(t)] if by_day is not None and t < s_time else ctx
            rf = report_features(c, td, j)            # every stop ahead: ETA and risk
            if rf is None:
                stats["reports_not_between_stops"] += 1
                continue
            # No leakage: nothing used was known after t, and the targets were not known.
            assert rf.max_known <= t + 1e-6, (trip.key, j, rf.max_known - t)
            stats["reports_checked"] += 1
            ids = {"observation_id": td.obs_ids[j], "trip_key": trip.key,
                   "vehicle_ref": trip.vehicle_ref, "branch_index": td.branch.branch_index,
                   "t": t}

            label = risk_label(rf, end, stats=stats)
            if label is not None:
                w_end, delay = label
                if t >= s_time or w_end < s_time:
                    risk_cols.add({**ids, **risk_features(rf), "window_end": w_end,
                                   "split": "test" if t >= s_time else "train",
                                   "window_s": w_end - t, "future_delay_s": delay,
                                   "delay_onset_s": delay_onset(rf, w_end, delay),
                                   "delay_event": int(delay > DELAY_EVENT_THRESHOLD_S)})
                else:
                    stats["risk_straddling_split"] += 1

            if not targets:
                continue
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
                    **ids, "stop_seq": p.seq, "atco_code": td.branch.stops[p.seq].atco_code or "",
                    "passed_at": p.t, "split": split,
                    "eta_s": p.t - t, "target_gap_s": p.gap_s,
                    **rf.values, **target_features(rf, p.seq),
                })

    df = cols.frame()
    risk_df = risk_cols.frame()
    if countdown and len(df):
        add_countdown(conn, df, lines)
    stats.update({"trips": len(index.trips), "samples": len(df), "risk_samples": len(risk_df)})
    meta = {
        "features_version": FEATURES_VERSION,
        "matcher_version": matcher.MATCHER_VERSION,
        "arrivals_version": arrivals.ARRIVALS_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "risk_version": RISK_VERSION, "risk_horizon_min": RISK_HORIZON_S / 60,
        "delay_event_threshold_s": DELAY_EVENT_THRESHOLD_S,
        "lines": lines, "horizon_min": horizon_min,
        "medians": "in-sample" if in_sample_medians else "leave-one-day-out",
        "service_day_start_h": SERVICE_DAY_START_H,
        "train_service_days": {date.fromordinal(d).isoformat(): day_reports[d] for d in train_days},
        "split_at": None if math.isinf(s_time) else _iso(s_time),
        "test_frac": test_frac if not split_at else None,
        "data_from": _iso(float(df["t"].min())) if len(df) else None,
        "data_to": _iso(float(df["t"].max())) if len(df) else None,
        "stats": dict(stats),
    }
    history.meta = meta
    return df, risk_df, history, meta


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
def checks(df: pd.DataFrame, meta: dict, risk_df: Optional[pd.DataFrame] = None) -> list[str]:
    s = meta["stats"]
    out = [f"{s.get('trips', 0)} trips, {s.get('reports', 0)} reports → {len(df)} samples "
           f"(horizon {meta['horizon_min']} min); split at {meta['split_at'] or '— (all train)'}; "
           f"{s.get('samples_straddling_split', 0)} samples straddling the split dropped; "
           f"leakage check passed on {s.get('reports_checked', 0)} reports"]
    out.append(medians_check(meta))
    if risk_df is not None:
        out.extend(risk_checks(risk_df, meta))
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


def medians_check(meta: dict) -> str:
    days = meta.get("train_service_days") or {}
    listed = (f"training service days (reports): "
              + (", ".join(f"{d} {n}" for d, n in days.items()) if days else "none"))
    if meta.get("medians") == "in-sample":
        return f"Medians: in-sample, t11.1 behaviour (comparison only); {listed}"
    line = (f"Medians: training samples leave their own service day out; test samples use the "
            f"whole training period; {listed}")
    full = sum(n >= MIN_DAY_REPORTS for n in days.values())
    if full < 3:
        line += (f". WARNING: {full} training day(s) with at least {MIN_DAY_REPORTS} reports; "
                 f"fewer than 3 leaves each day's medians to very few other days")
    return line


def risk_checks(risk_df: pd.DataFrame, meta: dict) -> list[str]:
    s = meta["stats"]
    out = [f"Risk: {len(risk_df)} samples (one per report, window {meta['risk_horizon_min']:.0f} min, "
           f"event = future_delay_s > {meta['delay_event_threshold_s']:.0f} s); dropped: "
           f"{s.get('risk_censored', 0)} censored (track ends before the window), "
           f"{s.get('risk_gap', 0)} with a report gap at the window end, "
           f"{s.get('risk_after_route_end', 0)} after the route end, "
           f"{s.get('risk_straddling_split', 0)} straddling the split"]
    if not len(risk_df):
        return out
    cut = (risk_df["window_s"] < meta["risk_horizon_min"] * 60 - 1e-6).mean()
    rate = risk_df.groupby(["split", "line_ref"], observed=True)["delay_event"].agg(["mean", "size"])
    out.append(f"  windows cut at the route end {cut:.0%}; delay_event rate by split and line: "
               + ", ".join(f"{sp}/{ln} {r['mean']:.0%} of {int(r['size'])}" for (sp, ln), r in rate.iterrows()))
    q = risk_df["future_delay_s"].quantile([.1, .5, .9])
    out.append(f"  future_delay_s: p10 {q[.1]:.0f} s, median {q[.5]:.0f} s, p90 {q[.9]:.0f} s")
    return out


def _with_iso_times(df: pd.DataFrame, columns: Iterable[str]) -> pd.DataFrame:
    out = df.copy()
    for c in columns:
        out[c] = pd.to_datetime(out[c], unit="s", utc=True).dt.strftime("%Y-%m-%dT%H:%M:%S+00:00")
    return out


def export(df: pd.DataFrame, history: History, out_dir: Path,
           risk_df: Optional[pd.DataFrame] = None) -> tuple[Path, Path]:
    """Write eta_<stamp>.csv.gz, history_<stamp>.json and (if given) risk_<stamp>.csv.gz.
    Returns the ETA and history paths; the risk file is named in the history meta."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%MZ")
    data_path = out_dir / f"eta_{stamp}.csv.gz"
    hist_path = out_dir / f"history_{stamp}.json"
    _with_iso_times(df, ("t", "passed_at")).to_csv(data_path, index=False, float_format="%.2f",
                                                   compression="gzip")
    history.meta = {**history.meta, "dataset_file": data_path.name}
    if risk_df is not None:
        risk_path = out_dir / f"risk_{stamp}.csv.gz"
        _with_iso_times(risk_df, ("t", "window_end")).to_csv(risk_path, index=False, float_format="%.2f",
                                                             compression="gzip")
        history.meta["risk_dataset_file"] = risk_path.name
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
    parser.add_argument("--in-sample-medians", action="store_true",
                        help="t11.1 behaviour: training samples use medians that include their own "
                             "day (comparison only)")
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
        df, risk_df, history, meta = build_datasets(conn, lines, args.horizon_min, args.test_frac,
                                                    args.split_at, countdown=not args.no_countdown,
                                                    in_sample_medians=args.in_sample_medians)
    finally:
        conn.close()
    print(f"Database: {args.db} | features {FEATURES_VERSION} | "
          f"built in {time.monotonic() - started:.1f} s")
    for line in checks(df, meta, risk_df):
        print(line)
    if not args.no_export and len(df):
        data_path, hist_path = export(df, history, args.out_dir, risk_df)
        print(f"Wrote {data_path} ({data_path.stat().st_size / 1e6:.1f} MB), "
              f"{history.meta['risk_dataset_file']} and {hist_path.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
