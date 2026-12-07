"""Tests for observed stop passages (T07).

Run from the repository root:
    python -m unittest discover -s Demo/tests -v
No network access. The database test reuses the synthetic east-west line of
test_matcher.py (outbound stops OA → OB → OC at about 0, 694 and 1388 m).
"""
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Demo/
sys.path.insert(0, str(Path(__file__).resolve().parent))      # Demo/tests/

import arrivals  # noqa: E402
import collector  # noqa: E402
import matcher  # noqa: E402
from arrivals import Report  # noqa: E402
from contract import parse_utc  # noqa: E402
from test_matcher import LAT_OUT, add_observation, insert_topology  # noqa: E402

POSITIONS = [0.0, 700.0, 1400.0]


def track(*points):
    """Clean track from (t, route_arc_m) pairs; observation ids are 0, 1, 2, ..."""
    return arrivals.clean_track([Report(i, float(t), float(a)) for i, (t, a) in enumerate(points)])


class CrossingTest(unittest.TestCase):
    def test_passage_time_is_interpolated(self):
        crossings, too_long = arrivals.find_crossings(track((0, 100), (60, 800)), POSITIONS)
        self.assertEqual(too_long, 0)
        self.assertEqual([c.index for c in crossings], [1])
        c = crossings[0]
        self.assertAlmostEqual(c.t, 600 / 700 * 60)
        self.assertEqual((c.gap_s, c.before_id, c.after_id), (60, 0, 1))

    def test_two_stops_between_the_same_reports(self):
        crossings, _ = arrivals.find_crossings(track((0, 100), (100, 1500)), POSITIONS)
        self.assertEqual([c.index for c in crossings], [1, 2])
        self.assertAlmostEqual(crossings[1].t, 1300 / 1400 * 100)

    def test_long_gap_is_dropped(self):
        crossings, too_long = arrivals.find_crossings(track((0, 100), (200, 800)), POSITIONS)
        self.assertEqual((crossings, too_long), ([], 1))

    def test_small_backward_move_is_standing_still(self):
        # 640 m is 10 m behind 650 m: kept, but counted as 650 m, so stop 1 is passed once.
        t = track((0, 100), (30, 650), (60, 640), (90, 750))
        self.assertEqual([p.arc for p in t], [100, 650, 650, 750])
        crossings, _ = arrivals.find_crossings(t, POSITIONS)
        self.assertEqual(len(crossings), 1)
        self.assertAlmostEqual(crossings[0].t, 75.0)

    def test_bad_reports_are_dropped(self):
        drops = Counter()
        t = arrivals.clean_track([
            Report(0, 0, 100), Report(1, 30, 650),
            Report(2, 60, 300),                    # 350 m backwards
            Report(3, 75, 5000),                   # 4.35 km in 45 s
            Report(4, 90, 750),
            Report(5, 95, 760, off_route=True),
        ], drops)
        self.assertEqual([p.report.observation_id for p in t], [0, 1, 4])
        self.assertEqual(drops, Counter(backward=1, too_fast=1, off_route=1))
        crossings, _ = arrivals.find_crossings(t, POSITIONS)
        self.assertAlmostEqual(crossings[0].t, 30 + 50 / 100 * 60)


class BuildTest(unittest.TestCase):
    def test_trip_passages_and_departure_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = collector.open_db(Path(tmp) / "bus.db")
            insert_topology(conn)
            # One outbound trip: waits at OA, leaves, passes OB, ends before OC.
            track_lons = [("10:00:00", -0.1000), ("10:00:30", -0.0995), ("10:01:00", -0.0950),
                          ("10:01:30", -0.0890), ("10:02:00", -0.0805)]
            for cycle in range(2):     # the second cycle repeats every report (BODS behaviour)
                for hms, lon in track_lons:
                    add_observation(conn, f"2026-12-06T10:02:{10 + cycle * 25}.000Z", "V1",
                                    f"2026-12-06T{hms}+00:00", lon=lon, lat=LAT_OUT)
            conn.execute("UPDATE vehicle_observations SET origin_ref = 'OA', "
                         "origin_aimed_departure = '2026-12-06T10:00:00+00:00'")
            conn.commit()
            matcher.run_historical(conn, matcher.load_topology_from_db(conn), ["38"])

            out = arrivals.build(conn)
            rows = conn.execute(
                "SELECT trip_key, method, stop_seq, atco_code, passed_at, gap_s "
                "FROM observed_arrivals ORDER BY passed_at").fetchall()
            self.assertEqual([(r[0], r[1], r[3]) for r in rows], [
                ("38|J1|2026-12-06", "departure", "OA"),
                ("38|J1|2026-12-06", "passage", "OB"),
            ])
            # Departure (30 m past OA) falls between the 10:00:00 and 10:00:30 reports,
            # the OB passage between 10:01:00 and 10:01:30.
            dep, ob = (parse_utc(r[4]) for r in rows)
            self.assertTrue(parse_utc("2026-12-06T10:00:00Z") < dep <= parse_utc("2026-12-06T10:00:30Z"))
            self.assertTrue(parse_utc("2026-12-06T10:01:00Z") < ob <= parse_utc("2026-12-06T10:01:30Z"))
            self.assertEqual([r[5] for r in rows], [30.0, 30.0])
            self.assertEqual(out["stats"]["trips"], 1)

            # Rebuilding gives the same rows, not duplicates.
            arrivals.build(conn)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM observed_arrivals").fetchone()[0], 2)

            # A time window (the live worker) keeps only the reports recorded from then on.
            topo = matcher.load_topology_from_db(conn)
            trips = arrivals.load_trips(conn, topo, ["38"], Counter(),
                                        since="2026-12-06T10:01:00+00:00")
            self.assertEqual([len(t.track) for t in trips], [3])
            conn.close()


if __name__ == "__main__":
    unittest.main()
