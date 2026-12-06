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
from pathlib import Path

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


def two_buses_db(tmp):
    """Two outbound buses 4 min apart, one report every 30 s, 0.0025° of longitude apart.
    Each passes OB (−0.09) 108 s after its first report at −0.099 (09:00:00 and 09:04:00
    UTC). OC is the end of the shape: the last report (−0.079) projects onto it, so OC is
    passed at that report, 240 s. A passage is known at the report after it."""
    conn = collector.open_db(Path(tmp) / "bus.db")
    insert_topology(conn)
    for vehicle, minute in (("V1", 0), ("V2", 4)):
        for i in range(9):
            s = minute * 60 + i * 30
            add_observation(conn, f"2026-12-07T09:{s // 60:02d}:{s % 60:02d}.500Z", vehicle,
                            f"2026-12-07T09:{s // 60:02d}:{s % 60:02d}+00:00",
                            lat=LAT_OUT, lon=-0.0990 + 0.0025 * i)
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


if __name__ == "__main__":
    unittest.main()
