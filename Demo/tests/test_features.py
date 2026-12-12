"""Tests for the features and ETA dataset (T11).

Run from the repository root:
    python -m unittest discover -s Demo/tests -v
No network access. Uses the synthetic east-west line of test_matcher.py: outbound stops
OA → OB → OC at about 0, 694 and 1388 m along the road shape.
"""
import json
import math
import sys
import tempfile
import unittest
from collections import Counter
from datetime import date
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Demo/
sys.path.insert(0, str(Path(__file__).resolve().parent))      # Demo/tests/

import arrivals  # noqa: E402
import collector  # noqa: E402
import features  # noqa: E402
import matcher  # noqa: E402
from arrivals import Report  # noqa: E402
from contract import parse_utc  # noqa: E402
from test_matcher import LAT_OUT, add_observation, insert_topology, topology_rows  # noqa: E402

OB_OC = ("38", "outbound", "OB", "OC")
OA_OB = ("38", "outbound", "OA", "OB")


def outbound_branch():
    stops, shape = topology_rows()
    return next(b for b in matcher.build_topology(stops, shape)["38"] if b.direction == "outbound")


BRANCH = outbound_branch()
POS = BRANCH.stop_positions_m        # [0, ~694, ~1388]


def trip(uid, points, vehicle=None):
    """TripData from (t, route_arc_m) points; passages come from arrivals.trip_events."""
    vehicle = vehicle or f"V{uid}"
    t = arrivals.Trip(f"38|J{uid}|d", vehicle, "38", f"J{uid}", None, None, branch=BRANCH,
                      track=arrivals.clean_track([Report(uid * 100 + i, float(tt), float(a))
                                                  for i, (tt, a) in enumerate(points)]))
    return features.trip_data(uid, t, arrivals.trip_events(t, Counter()), POS)


def context(trips, segment_values=None, headway_values=None, speed_values=None):
    index = features.Index(trips)
    history = features.History.from_values(segment_values or {}, headway_values or {},
                                           speed_values or {})
    index.attach_history(history)
    return features.FeatureContext(index, history)


class HistoryTest(unittest.TestCase):
    def test_fallback_chain(self):
        h = features.History.from_values(
            {OB_OC: [(0, 10, 60), (0, 10, 62), (0, 10, 64), (0, 11, 100)]},
            {("38", "outbound", "OB"): [(0, 10, 300)]}, {("38", "outbound"): [5.0]})
        self.assertEqual(h.segment_median(OB_OC, 0, 10, 700), 62)    # (day type, hour)
        self.assertEqual(h.segment_median(OB_OC, 1, 10, 700), 62)    # hour
        self.assertEqual(h.segment_median(OB_OC, 0, 11, 700), 63)    # all: too few at 11 h
        self.assertEqual(h.segment_median(OA_OB, 0, 10, 700), 140)   # length ÷ line speed
        self.assertAlmostEqual(h.segment_median(("99", "inbound", "X", "Y"), 0, 10, 130),
                               130 / features.DEFAULT_SPEED_MPS)
        self.assertEqual(h.headway_median(("38", "outbound", "OB"), 0, 10), 300)
        self.assertEqual(h.headway_median(("38", "outbound", "OC"), 0, 10), 300)   # line
        self.assertIsNone(h.headway_median(("73", "inbound", "Z"), 0, 10))

    def test_json_round_trip(self):
        h = features.History.from_values({OB_OC: [(0, 10, 60), (0, 10, 62), (0, 10, 64)]},
                                         {("38", "outbound", "OB"): [(1, 8, 300)]},
                                         {("38", "outbound"): [4.0]})
        back = features.History.from_json(json.loads(json.dumps(h.to_json())))
        self.assertEqual(back.segment_median(OB_OC, 0, 10, 1), 62)
        self.assertEqual(back.segment_median(OA_OB, 0, 10, 400), 100)
        self.assertEqual(back.headway_median(("38", "outbound", "OB"), 1, 8), 300)

    def test_fit_ignores_what_is_known_after_the_split(self):
        a = trip(1, [(0, POS[1] - 100), (100, POS[1]), (250, POS[2])])      # OB→OC known at 250
        c = trip(2, [(800, POS[1] - 100), (900, POS[1]), (1050, POS[2])])   # known at 1050
        index = features.Index([a, c])
        self.assertEqual(features.History.fit(index).segments[OB_OC]["all"], (150.0, 2))
        self.assertEqual(features.History.fit(index, before=600).segments[OB_OC]["all"], (150.0, 1))


def epoch(iso):
    return parse_utc(iso).timestamp()


D1 = epoch("2026-12-07T09:00:00+00:00")    # service day 7 Dec
D2 = epoch("2026-12-08T09:00:00+00:00")    # service day 8 Dec


def day_trip(uid, start, seconds_ob_oc):
    """A bus at OB 100 s after start, at OC seconds_ob_oc later (one OB→OC traversal), with
    a report halfway so that no gap exceeds ARRIVAL_MAX_GAP_S."""
    return trip(uid, [(start, POS[1] - 100), (start + 100, POS[1]),
                      (start + 100 + seconds_ob_oc / 2, (POS[1] + POS[2]) / 2),
                      (start + 100 + seconds_ob_oc, POS[2])])


class LeaveOneDayOutTest(unittest.TestCase):
    """t11.2: the medians of a training sample leave out its own service day."""

    def test_service_day_starts_at_4_london(self):
        sd = lambda iso: date.fromordinal(features.service_day(epoch(iso))).isoformat()
        self.assertEqual(sd("2026-12-07T03:59:59+00:00"), "2026-12-06")
        self.assertEqual(sd("2026-12-07T04:00:00+00:00"), "2026-12-07")
        self.assertEqual(sd("2026-07-01T02:59:59+00:00"), "2026-06-30")   # 03:59 BST
        self.assertEqual(sd("2026-07-01T03:00:00+00:00"), "2026-07-01")   # 04:00 BST

    def test_fit_can_leave_a_day_out(self):
        a, c = day_trip(1, D1, 150), day_trip(3, D1 + 200, 150)   # day 1, 200 s apart
        b = day_trip(2, D2, 300)                                   # day 2
        index = features.Index([a, b, c])
        day1 = features.service_day(D1)
        self.assertEqual(a.traversals[0].day, day1)
        full = features.History.fit(index)
        without = features.History.fit(index, exclude_day=day1)
        self.assertEqual(full.segments[OB_OC]["all"], (150.0, 3))
        self.assertEqual(without.segments[OB_OC]["all"], (300.0, 1))
        self.assertEqual(full.headways[("38", "outbound", "OB")]["all"], (200.0, 1))
        self.assertNotIn(("38", "outbound", "OB"), without.headways)     # day 1's headway

    def test_attach_history_measures_training_traversals_without_their_day(self):
        a, b = day_trip(1, D1, 150), day_trip(2, D2, 300)
        index = features.Index([a, b])
        history = features.History.fit(index)                        # median 225
        by_day = {d: features.History.fit(index, exclude_day=d)
                  for d in (features.service_day(D1), features.service_day(D2))}
        delays = lambda: (a.traversals[0].delay, b.traversals[0].delay)
        index.attach_history(history)                                # worker: one History
        self.assertEqual(delays(), (-75, 75))
        index.attach_history(history, by_day)                        # all training
        self.assertEqual(delays(), (150 - 300, 300 - 150))
        index.attach_history(history, by_day, before=D2)             # b after the split
        self.assertEqual(delays(), (150 - 300, 300 - 225))


class ReportFeaturesTest(unittest.TestCase):
    def test_partial_segment_and_distances(self):
        bus = trip(1, [(0, POS[1] / 2)])
        ctx = context([bus], {OA_OB: [(0, 0, 100)], OB_OC: [(0, 0, 200)]})
        rf = features.report_features(ctx, bus, 0)
        self.assertEqual(rf.next_idx, 1)
        t1, t2 = features.target_features(rf, 1), features.target_features(rf, 2)
        self.assertAlmostEqual(t1["hist_travel_s"], 50)      # half of OA→OB
        self.assertAlmostEqual(t2["hist_travel_s"], 250)     # + all of OB→OC
        self.assertEqual((t1["stops_ahead"], t2["stops_ahead"]), (1, 2))
        self.assertAlmostEqual(t2["dist_to_stop_m"], POS[2] - POS[1] / 2)

    def test_ahead_delay_uses_only_traversals_known_by_t(self):
        a = trip(1, [(0, POS[1] - 100), (100, POS[1]), (250, POS[2])])  # OB→OC in 150 s, known 250
        b = trip(2, [(240, 100), (260, 200)])
        ctx = context([a, b], {OB_OC: [(0, 0, 100)]})                     # median 100 → delay +50
        before = features.target_features(features.report_features(ctx, b, 0), 2)
        after = features.target_features(features.report_features(ctx, b, 1), 2)
        self.assertEqual((before["ahead_delay_s"], before["ahead_coverage"]), (0, 0))
        self.assertAlmostEqual(after["ahead_delay_s"], 50)
        self.assertAlmostEqual(after["ahead_coverage"], 0.5)                # OA→OB unobserved

    def test_headway_needs_the_previous_passage_to_be_known(self):
        # Bus 1 passes OB at ~342 s, but that is only known at its next report (430 s).
        a = trip(1, [(260, 600), (430, 794)])
        b = trip(2, [(350, POS[1] - 50), (400, POS[1]), (420, POS[1] + 50), (440, POS[1] + 90)])
        ctx = context([a, b], headway_values={("38", "outbound", "OB"): [(0, 0, 50)]})
        self.assertTrue(math.isnan(features.report_features(ctx, b, 2).values["headway_s"]))
        late = features.report_features(ctx, b, 3)
        passed_a = a.passages[0].t
        self.assertAlmostEqual(late.values["headway_s"], 400 - passed_a)
        self.assertAlmostEqual(late.values["headway_ratio"], (400 - passed_a) / 50)
        self.assertLessEqual(late.max_known, late.t)

    def test_average_speed_window(self):
        bus = trip(1, [(0, 0), (30, 100), (100, 400), (500, 900)])
        ctx = context([bus])
        speed = lambda j: features.report_features(ctx, bus, j).values["avg_speed_kmh"]
        self.assertTrue(math.isnan(speed(1)))          # only 30 s of history
        self.assertAlmostEqual(speed(2), 400 / 100 * 3.6)
        self.assertTrue(math.isnan(speed(3)))          # nothing else in the last 5 min


def median_pace(t, seconds_per_segment=100.0):
    """route_arc_m at time t of a bus that takes seconds_per_segment on each segment."""
    k = min(int(t // seconds_per_segment), len(POS) - 2)
    w = min(1.0, (t - k * seconds_per_segment) / seconds_per_segment)
    return POS[k] + w * (POS[k + 1] - POS[k])


class RiskTest(unittest.TestCase):
    MEDIANS = {OA_OB: [(0, 0, 100)], OB_OC: [(0, 0, 100)]}    # 100 s per segment

    def label(self, points, j=0):
        bus = trip(1, points)
        ctx = context([bus], self.MEDIANS)
        rf = features.report_features(ctx, bus, j)
        stats = Counter()
        return features.risk_label(rf, features.route_end(bus), stats=stats), stats, bus

    def test_median_pace_has_no_delay_and_the_layover_is_not_counted(self):
        # At the medians' pace to the last stop (t = 200), then 10 min standing there.
        points = ([(t, median_pace(t)) for t in range(10, 200, 20)] + [(200, POS[2])]
                  + [(t, POS[2]) for t in range(230, 830, 30)])
        (w_end, delay), _, bus = self.label(points)
        self.assertEqual(features.route_end(bus), (200, POS[2]))
        self.assertEqual(w_end, 200)                  # window cut at the route end
        self.assertAlmostEqual(delay, 0, places=6)    # 190 s taken, 90 + 100 s of medians

    def test_slow_bus_is_a_delay_event(self):
        points = ([(t, median_pace(t, 200)) for t in range(20, 400, 40)] + [(400, POS[2])])
        (w_end, delay), _, _ = self.label(points)
        self.assertEqual(w_end, 400)
        self.assertAlmostEqual(delay, 380 - 190, places=6)
        self.assertGreater(delay, features.DELAY_EVENT_THRESHOLD_S)

    def test_stuck_bus_without_passages_is_a_delay_event(self):
        stuck = POS[1] / 2
        points = [(t, stuck) for t in range(0, 1230, 30)] + [(1260, stuck + 60), (1290, stuck + 120)]
        (w_end, delay), _, bus = self.label(points)
        self.assertIsNone(features.route_end(bus))
        self.assertEqual(w_end, features.RISK_HORIZON_S)
        self.assertAlmostEqual(delay, features.RISK_HORIZON_S)     # no progress in 15 min

    def onset(self, points, j=0, **kw):
        bus = trip(1, points)
        rf = features.report_features(context([bus], self.MEDIANS), bus, j)
        w_end, delay = features.risk_label(rf, features.route_end(bus))
        return features.delay_onset(rf, w_end, delay, **kw), rf.t, w_end

    def test_delay_onset(self):
        # Half the medians' pace: the delay grows as half the elapsed time, so it passes
        # 120 s 240 s after the report (t = 260, itself a report: no interpolation needed).
        slow = [(t, median_pace(t, 200)) for t in range(20, 400, 40)] + [(400, POS[2])]
        onset, t, w_end = self.onset(slow)
        self.assertAlmostEqual(onset, 240, places=6)
        self.assertLessEqual(onset, w_end - t)
        # 130 s lies between the reports at 260 s (120 s of delay) and 300 s (140 s).
        self.assertAlmostEqual(self.onset(slow, threshold=130)[0], 260, places=6)
        # No progress at all: the delay is the elapsed time.
        stuck = POS[1] / 2
        points = [(t, stuck) for t in range(0, 1230, 50)] + [(1260, stuck + 60), (1290, stuck + 120)]
        self.assertAlmostEqual(self.onset(points)[0], features.DELAY_EVENT_THRESHOLD_S, places=6)

    def test_no_onset_without_delay(self):
        points = ([(t, median_pace(t)) for t in range(10, 200, 20)] + [(200, POS[2])]
                  + [(t, POS[2]) for t in range(230, 830, 30)])
        self.assertTrue(math.isnan(self.onset(points)[0]))

    def test_unobserved_windows_are_dropped(self):
        # The track stops 1 km before the last stop at t = 300: censored.
        result, stats, _ = self.label([(t, 100 + t) for t in range(0, 330, 30)])
        self.assertIsNone(result)
        self.assertEqual(stats["risk_censored"], 1)
        # 220 s between the reports around the window end (900 s): no interpolation.
        result, stats, _ = self.label([(t, 100 + t / 2) for t in range(0, 810, 30)] + [(1000, 700)])
        self.assertIsNone(result)
        self.assertEqual(stats["risk_gap"], 1)

    def test_risk_features_of_the_window(self):
        bus = trip(1, [(0, POS[1] / 2)])
        ctx = context([bus], {OA_OB: [(0, 0, 100)], OB_OC: [(0, 0, 200)]})
        rf = features.report_features(ctx, bus, 0)             # cum_median = [50, 250]
        full = features.risk_features(rf)
        self.assertEqual((full["window_stops"], full["window_median_s"]), (2, 250))
        self.assertEqual(full["line_ref"], "38")
        short = features.risk_features(rf, horizon_s=100)
        self.assertEqual((short["window_stops"], short["window_median_s"]), (1, 100))
        self.assertEqual((short["ahead_delay_window_s"], short["ahead_coverage_window"]), (0, 0))
        none = features.risk_features(rf, horizon_s=40)
        self.assertEqual(none["window_stops"], 0)
        self.assertTrue(math.isnan(none["ahead_coverage_window"]))
        self.assertEqual(set(full), {*features.RISK_FEATURE_COLUMNS, *features.CATEGORICAL_FEATURES})
        # Median time to a point inside the next segment: half of OB→OC after OA→OB's half.
        self.assertAlmostEqual(features.median_time_to(rf, (POS[1] + POS[2]) / 2), 150)


def add_buses(conn, day, vehicles, step=0.0025, reports=9):
    """Outbound buses from −0.099 to −0.079, one report every 30 s, `step`° of longitude
    apart; vehicles = ((vehicle_ref, start minute after 09:00 UTC), ...)."""
    for vehicle, minute in vehicles:
        for i in range(reports):
            s = minute * 60 + i * 30
            hms = f"09:{s // 60:02d}:{s % 60:02d}"
            add_observation(conn, f"{day}T{hms}.500Z", vehicle, f"{day}T{hms}+00:00",
                            lat=LAT_OUT, lon=-0.0990 + step * i)


def two_buses_db(tmp, slow_next_day=False):
    """Two outbound buses 4 min apart, one report every 30 s, 0.0025° of longitude apart.
    Each passes OB (−0.09) 108 s after its first report at −0.099 (09:00:00 and 09:04:00
    UTC). OC is the end of the shape: the last report (−0.079) projects onto it, so OC is
    passed at that report, 240 s. A passage is known at the report after it.
    slow_next_day: also V3 and V4 on 8 Dec at the same times, at half the speed."""
    conn = collector.open_db(Path(tmp) / "bus.db")
    insert_topology(conn)
    add_buses(conn, "2026-12-07", (("V1", 0), ("V2", 4)))
    if slow_next_day:
        add_buses(conn, "2026-12-08", (("V3", 0), ("V4", 4)), step=0.00125, reports=17)
    conn.commit()
    matcher.run_historical(conn, matcher.load_topology_from_db(conn), ["38"])
    return conn


def ts(hms):
    return parse_utc(f"2026-12-07T{hms}+00:00").timestamp()


class DatasetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = two_buses_db(self.tmp.name)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_samples_targets_and_headway(self):
        df, history, meta = features.build_dataset(self.conn, test_frac=0, countdown=False)
        self.assertEqual(len(df), 24)      # per bus: 4 reports × 2 stops + 4 reports × 1 stop
        self.assertEqual(set(df["split"]), {"train"})
        self.assertTrue(((df["eta_s"] - (df["passed_at"] - df["t"])).abs() < 1e-9).all())
        first = df[(df["vehicle_ref"] == "V2") & (df["t"] == ts("09:04:00"))]
        self.assertEqual(sorted(first["atco_code"]), ["OB", "OC"])
        self.assertAlmostEqual(first.loc[first["atco_code"] == "OB", "eta_s"].item(), 108, delta=1)
        self.assertAlmostEqual(first.loc[first["atco_code"] == "OC", "eta_s"].item(), 240, delta=1)
        # V1's OB→OC traversal is known at 09:04:00, exactly V2's first report.
        self.assertEqual(first.loc[first["atco_code"] == "OC", "ahead_coverage"].item(), 0.5)
        # V2 passed OB 240 s after V1; known once V2 is past OB.
        after_ob = df[(df["vehicle_ref"] == "V2") & (df["t"] >= ts("09:06:00"))]
        self.assertEqual(len(after_ob), 4)
        self.assertTrue(((after_ob["headway_s"] - 240).abs() < 1).all())
        self.assertTrue(df[df["vehicle_ref"] == "V1"]["headway_s"].isna().all())
        self.assertEqual(meta["stats"]["reports"], 16)

    def test_chronological_split_drops_straddling_samples(self):
        df, history, meta = features.build_dataset(self.conn, split_at="2026-12-07T09:05:00Z",
                                                   countdown=False)
        s = ts("09:05:00")
        train, test = df[df["split"] == "train"], df[df["split"] == "test"]
        self.assertEqual((len(train), len(test)), (12, 8))
        self.assertTrue((train["passed_at"] < s).all())
        self.assertTrue((test["t"] >= s).all())
        self.assertEqual(meta["stats"]["samples_straddling_split"], 4)
        # Medians come from V1 only: V2's traversals are known after the split.
        self.assertEqual(history.segments[OB_OC]["all"][1], 1)

    def test_risk_samples(self):
        # Both buses run at a constant speed to OC, the end of the route (reached at 240 s):
        # 8 reports each between two stops, windows cut there, no delay event. The delay is
        # not exactly 0 (±11 s): the last report lies beyond the end of the shape, so the OC
        # passage (and the OB→OC median, 132 s) is a little later than the bus got there.
        # One day only: with the t11.2 medians it would have no other day to compare with.
        df, risk, history, meta = features.build_datasets(self.conn, test_frac=0, countdown=False,
                                                          in_sample_medians=True)
        self.assertEqual(len(df), 24)                     # the ETA samples are unchanged
        self.assertEqual(len(risk), 16)
        self.assertEqual(list(risk.columns), list(features.RISK_EXPORT_COLUMNS))
        self.assertEqual(set(risk["split"]), {"train"})
        self.assertTrue((risk["future_delay_s"].abs() < 15).all())
        self.assertEqual(int(risk["delay_event"].sum()), 0)
        self.assertTrue(risk["delay_onset_s"].isna().all())    # the delay never reaches 120 s
        v1 = risk[risk["vehicle_ref"] == "V1"]
        self.assertTrue((v1["window_end"] == ts("09:04:00")).all())
        self.assertEqual(meta["risk_version"], features.RISK_VERSION)

    def test_risk_split(self):
        df, risk, history, meta = features.build_datasets(
            self.conn, split_at="2026-12-07T09:05:00Z", countdown=False)
        s = ts("09:05:00")
        train, test = risk[risk["split"] == "train"], risk[risk["split"] == "test"]
        self.assertEqual((len(train), len(test)), (8, 6))
        self.assertTrue((train["window_end"] < s).all())
        self.assertTrue((test["t"] >= s).all())
        self.assertEqual(meta["stats"]["risk_straddling_split"], 2)

    def test_export_writes_the_risk_file(self):
        df, risk, history, meta = features.build_datasets(self.conn, test_frac=0, countdown=False)
        data_path, hist_path = features.export(df, history, Path(self.tmp.name) / "out", risk)
        risk_path = data_path.with_name(data_path.name.replace("eta_", "risk_"))
        self.assertTrue(risk_path.exists())
        saved = json.loads(hist_path.read_text(encoding="utf-8"))["meta"]
        self.assertEqual(saved["risk_dataset_file"], risk_path.name)


class TwoDaysDatasetTest(unittest.TestCase):
    """t11.2 end to end: the same two trips on a fast day (7 Dec) and a slow day (8 Dec)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = two_buses_db(self.tmp.name, slow_next_day=True)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def build(self, **kw):
        return features.build_datasets(self.conn, countdown=False, **kw)

    def test_training_samples_use_the_other_days_medians(self):
        df, risk, history, meta = self.build(test_frac=0)
        ins, ins_risk, ins_history, ins_meta = self.build(test_frac=0, in_sample_medians=True)
        self.assertEqual(meta["medians"], "leave-one-day-out")
        self.assertEqual(ins_meta["medians"], "in-sample")
        self.assertEqual(meta["train_service_days"], {"2026-12-07": 18, "2026-12-08": 34})
        self.assertIn("WARNING: 0 training day(s)", features.medians_check(meta))
        # The saved History (the worker's) pools both days in both variants.
        self.assertEqual(history.segments[OB_OC]["all"], ins_history.segments[OB_OC]["all"])
        self.assertEqual(history.segments[OB_OC]["all"][1], 4)
        # Same samples, in the same order; only the medians differ.
        self.assertEqual(list(df["observation_id"]), list(ins["observation_id"]))
        slow = df["vehicle_ref"].isin(["V3", "V4"]).to_numpy()
        lodo, pooled = df["hist_travel_s"].to_numpy(), ins["hist_travel_s"].to_numpy()
        self.assertTrue((lodo[~slow] > pooled[~slow]).all())   # fast day: slow day's medians
        self.assertTrue((lodo[slow] < pooled[slow]).all())     # slow day: fast day's medians
        # The risk label follows: against the fast day's medians, the slow day is late.
        r_slow = risk["vehicle_ref"].isin(["V3", "V4"])
        i_slow = ins_risk["vehicle_ref"].isin(["V3", "V4"])
        self.assertGreater(risk.loc[r_slow, "future_delay_s"].mean(),
                           ins_risk.loc[i_slow, "future_delay_s"].mean())
        self.assertLess(risk.loc[~r_slow, "future_delay_s"].mean(),
                        ins_risk.loc[~i_slow, "future_delay_s"].mean())
        self.assertGreater(int(risk.loc[r_slow, "delay_event"].sum()), 0)

    def test_test_samples_are_unchanged(self):
        split = "2026-12-08T04:00:00Z"            # train = 7 Dec, test = 8 Dec
        df, risk, history, meta = self.build(split_at=split)
        ins, ins_risk, _, _ = self.build(split_at=split, in_sample_medians=True)
        self.assertEqual(list(meta["train_service_days"]), ["2026-12-07"])
        self.assertEqual(history.segments[OB_OC]["all"][1], 2)          # day 1 only
        for a, b in ((df, ins), (risk, ins_risk)):
            test_a = a[a["split"] == "test"].reset_index(drop=True)
            test_b = b[b["split"] == "test"].reset_index(drop=True)
            self.assertGreater(len(test_a), 0)
            pd.testing.assert_frame_equal(test_a, test_b)


if __name__ == "__main__":
    unittest.main()
