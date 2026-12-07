"""Tests for the route matcher (T06).

Run from the repository root:
    python -m unittest discover -s Demo/tests -v
No network access: topology and observations are small synthetic samples.

The synthetic line "38" runs along one east-west road (latitude 51.5), about 1.4 km:
    outbound  OA (-0.10) → OB (-0.09) → OC (-0.08)   heading east (90°)
    inbound   IC (-0.08) → IB (-0.09) → IA (-0.10)   heading west (270°), ~5 m further north
"""
import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Demo/

import collector  # noqa: E402
import matcher  # noqa: E402
from matcher import Stop, Vehicle  # noqa: E402

LAT_OUT, LAT_IN = 51.5, 51.50005
STOP_LONS = (-0.10, -0.09, -0.08)
SHAPE_LONS = (-0.10, -0.095, -0.09, -0.085, -0.08)


def topology_rows():
    """route_stops and route_geometry rows for the synthetic line."""
    stops, shape = [], []
    for direction, lat, names, lons in (
        ("outbound", LAT_OUT, ("OA", "OB", "OC"), STOP_LONS),
        ("inbound", LAT_IN, ("IC", "IB", "IA"), STOP_LONS[::-1]),
    ):
        for seq, (name, lon) in enumerate(zip(names, lons)):
            stops.append({"line_ref": "38", "direction": direction, "branch_index": 0,
                          "sequence_order": seq, "atco_code": name, "stop_name": name,
                          "lat": lat, "lon": lon})
        shape_lons = SHAPE_LONS if direction == "outbound" else SHAPE_LONS[::-1]
        for order, lon in enumerate(shape_lons):
            shape.append({"line_ref": "38", "direction": direction, "branch_index": 0,
                          "vertex_order": order, "lat": lat, "lon": lon})
    return stops, shape


def insert_topology(conn, with_geometry=True):
    stops, shape = topology_rows()
    conn.executemany(
        "INSERT INTO route_stops (line_ref, direction, branch_index, sequence_order, "
        "atco_code, stop_name, latitude, longitude, fetched_at) "
        "VALUES (:line_ref, :direction, :branch_index, :sequence_order, :atco_code, "
        ":stop_name, :lat, :lon, 't')", stops)
    if with_geometry:
        conn.executemany(
            "INSERT INTO route_geometry (line_ref, direction, branch_index, vertex_order, "
            "latitude, longitude, fetched_at) "
            "VALUES (:line_ref, :direction, :branch_index, :vertex_order, :lat, :lon, 't')",
            shape)
    conn.commit()


def add_observation(conn, fetched_at, vehicle_ref, recorded_at, direction_ref="1",
                    lat=LAT_OUT, lon=-0.085, bearing=90.0):
    return conn.execute(
        "INSERT INTO vehicle_observations (fetched_at, recorded_at, line_ref, vehicle_ref, "
        "direction_ref, direction, bearing, latitude, longitude, vehicle_journey_ref) "
        "VALUES (?, ?, '38', ?, ?, ?, ?, ?, ?, 'J1')",
        (fetched_at, recorded_at, vehicle_ref, direction_ref,
         collector.tfl_direction(direction_ref), bearing, lat, lon)).lastrowid


def bus(lat, lon, direction=None, bearing=None):
    return Vehicle(vehicle_ref="V", line_ref="38", direction=direction,
                   recorded_at="2026-12-06T10:00:00+00:00", lat=lat, lon=lon, bearing=bearing)


class DirectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stops, shape = topology_rows()
        cls.branches = matcher.build_topology(stops, shape)["38"]

    def test_direction_ref_picks_own_direction(self):
        # On the outbound side of the road, but reporting direction "2" (inbound).
        r = matcher.match_vehicle(bus(LAT_OUT, -0.085, direction="2"), self.branches)
        self.assertEqual(r.direction, "inbound")
        self.assertEqual(r.direction_source, "direction_ref")
        self.assertEqual(r.branch.arc_source, "road")
        # Going west from IC (-0.08), the stop ahead is IB (-0.09).
        self.assertEqual((r.seg_from.atco_code, r.seg_to.atco_code), ("IC", "IB"))
        self.assertAlmostEqual(r.seg_t, 0.5, delta=0.02)
        self.assertAlmostEqual(r.route_arc_m, r.branch.stop_positions_m[1] / 2, delta=10)

        r = matcher.match_vehicle(bus(LAT_IN, -0.085, direction="1"), self.branches)
        self.assertEqual(r.direction, "outbound")
        self.assertEqual((r.seg_from.atco_code, r.seg_to.atco_code), ("OB", "OC"))

    def test_bearing_fallback(self):
        r = matcher.match_vehicle(bus(LAT_OUT, -0.085, bearing=270.0), self.branches)
        self.assertEqual((r.direction, r.direction_source), ("inbound", "bearing"))
        self.assertAlmostEqual(r.heading_diff_deg, 0.0, delta=1.0)

        # An unknown DirectionRef behaves like a missing one.
        r = matcher.match_vehicle(bus(LAT_IN, -0.085, direction="3", bearing=90.0), self.branches)
        self.assertEqual((r.direction, r.direction_source), ("outbound", "bearing"))

    def test_no_direction_no_bearing_uses_nearest(self):
        r = matcher.match_vehicle(bus(LAT_IN + 0.00001, -0.085), self.branches)
        self.assertEqual((r.direction, r.direction_source), ("inbound", "all"))
        self.assertIsNone(r.heading_diff_deg)


class PreparedBranchTest(unittest.TestCase):
    def setUp(self):
        # A bent road: east, then north-east, then north.
        self.shape = [(51.50, -0.10), (51.50, -0.09), (51.505, -0.085),
                      (51.51, -0.084), (51.52, -0.084)]
        self.stops = [Stop(0, i, f"S{i}", f"S{i}", lat, lon) for i, (lat, lon) in enumerate(
            [(51.50003, -0.0995), (51.5001, -0.092), (51.5052, -0.0851), (51.5149, -0.0839)])]

    def test_stop_positions_equal_direct_calculation(self):
        b = matcher.prepare_branch("38", "outbound", 0, self.stops, self.shape)
        cum = matcher._cumulative_arc_lengths(self.shape)
        self.assertEqual(b.stop_arcs, matcher._stop_arc_positions(self.stops, self.shape, cum))
        self.assertTrue(b.stop_arcs_increasing)
        self.assertEqual(b.stop_positions_m[0], 0.0)

        # A bus position computed with the stored arcs equals a fresh projection.
        p = (51.5076, -0.0846)
        m = matcher.match_on_branch(p, b)
        d, arc, _, _ = matcher._project_point_to_polyline(p, self.shape, cum)
        self.assertAlmostEqual(m.dist_m, d)
        self.assertAlmostEqual(m.route_arc_m, arc - b.stop_arcs[0])
        self.assertEqual((m.branch.stops[m.seg_index].atco_code,
                          m.branch.stops[m.seg_index + 1].atco_code), ("S2", "S3"))

    def test_shape_in_wrong_order_falls_back_to_stops(self):
        b = matcher.prepare_branch("38", "outbound", 0, self.stops, self.shape[::-1])
        self.assertFalse(b.stop_arcs_increasing)
        self.assertEqual(b.arc_source, "stops")
        m = matcher.match_on_branch((51.5001, -0.095), b)
        self.assertEqual(m.seg_index, 0)
        seg_len = b.chord_cum[1] - b.chord_cum[0]
        self.assertAlmostEqual(m.route_arc_m, m.seg_t * seg_len)


class DatabaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.conn = collector.open_db(self.dir / "bus.db")
        insert_topology(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_live_uses_latest_cycle_and_drops_stale(self):
        add_observation(self.conn, "2026-12-06T10:00:00.000Z", "V1", "2026-12-06T09:59:40+00:00")
        add_observation(self.conn, "2026-12-06T10:00:25.000Z", "V1", "2026-12-06T10:00:05+00:00")
        add_observation(self.conn, "2026-12-06T10:00:25.000Z", "V2", "2026-12-06T09:53:00+00:00")
        add_observation(self.conn, "2026-12-06T10:00:25.000Z", "V3", None)
        self.conn.commit()

        fresh, dropped = matcher.load_live_vehicles(self.conn, "38")
        self.assertEqual([(v.vehicle_ref, v.recorded_at) for v in fresh],
                         [("V1", "2026-12-06T10:00:05+00:00")])
        self.assertEqual(dropped, 2)

        fresh, dropped = matcher.load_live_vehicles(self.conn, "38", max_staleness_s=600)
        self.assertEqual([v.vehicle_ref for v in fresh], ["V1", "V2"])
        self.assertEqual(dropped, 1)

        with contextlib.redirect_stdout(io.StringIO()):
            matcher.export_samples(self.conn, "38", self.dir / "samples")
        exported = json.loads((self.dir / "samples" / "vehicles_38_latest.json").read_text())
        self.assertEqual([v["vehicle_ref"] for v in exported["vehicles"]], ["V1"])

    def test_repeated_report_matched_once(self):
        first = add_observation(self.conn, "2026-12-06T10:00:00.000Z", "V1", "2026-12-06T09:59:50+00:00")
        for cycle in ("2026-12-06T10:00:25.000Z", "2026-12-06T10:00:50.000Z"):
            add_observation(self.conn, cycle, "V1", "2026-12-06T09:59:50+00:00")  # repeat
        later = add_observation(self.conn, "2026-12-06T10:01:15.000Z", "V1",
                                "2026-12-06T10:01:00+00:00", lon=-0.083)
        other = add_observation(self.conn, "2026-12-06T10:01:15.000Z", "V2",
                                "2026-12-06T10:01:05+00:00", direction_ref="2",
                                lat=LAT_IN, lon=-0.095, bearing=270.0)
        self.conn.commit()
        topo = matcher.load_topology_from_db(self.conn)

        out = matcher.run_historical(self.conn, topo, ["38"])
        self.assertEqual((out["rows_in_range"], out["reports"], out["repeats_removed"]), (5, 3, 2))
        rows = self.conn.execute(
            "SELECT observation_id, direction, seg_to_atco, vehicle_journey_ref, matcher_version "
            "FROM vehicle_matches ORDER BY observation_id").fetchall()
        self.assertEqual([tuple(r) for r in rows], [
            (first, "outbound", "OC", "J1", matcher.MATCHER_VERSION),
            (later, "outbound", "OC", "J1", matcher.MATCHER_VERSION),
            (other, "inbound", "IA", "J1", matcher.MATCHER_VERSION),
        ])

        # Re-running only matches new reports; --rematch redoes them all.
        self.assertEqual(matcher.run_historical(self.conn, topo, ["38"])["to_match"], 0)
        self.assertEqual(matcher.run_historical(self.conn, topo, ["38"], rematch=True)["to_match"], 3)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM vehicle_matches").fetchone()[0], 3)

        # --since / --until select on recorded_at.
        out = matcher.run_historical(self.conn, topo, ["38"], since="2026-12-06T10:01:00+00:00",
                                     until="2026-12-06T10:01:05+00:00", rematch=True)
        self.assertEqual((out["rows_in_range"], out["to_match"]), (1, 1))
        # Without rematch, a window only looks at the matches inside it.
        out = matcher.run_historical(self.conn, topo, ["38"], since="2026-12-06T10:01:00+00:00")
        self.assertEqual((out["reports"], out["already_matched"], out["to_match"]), (2, 2, 0))


class OldDatabaseTest(unittest.TestCase):
    """Databases from before T02 (the one committed with Api_service): no `direction`
    column and no road shapes."""

    def test_direction_ref_and_straight_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(str(Path(tmp) / "old.db"))
            conn.row_factory = sqlite3.Row
            conn.executescript("""
                CREATE TABLE vehicle_observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, fetched_at TEXT NOT NULL,
                    recorded_at TEXT, line_ref TEXT, published_line_name TEXT,
                    vehicle_ref TEXT, operator_ref TEXT, direction_ref TEXT,
                    destination_name TEXT, bearing REAL, latitude REAL, longitude REAL,
                    raw_payload_id INTEGER);
                CREATE TABLE route_stops (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, line_ref TEXT NOT NULL,
                    direction TEXT NOT NULL, branch_index INTEGER NOT NULL,
                    sequence_order INTEGER NOT NULL, atco_code TEXT, stop_name TEXT,
                    latitude REAL, longitude REAL, fetched_at TEXT NOT NULL);
            """)
            insert_topology(conn, with_geometry=False)
            conn.execute(
                "INSERT INTO vehicle_observations (fetched_at, recorded_at, line_ref, "
                "vehicle_ref, direction_ref, bearing, latitude, longitude) "
                "VALUES ('2026-12-06T10:00:25.000Z', '2026-12-06T10:00:05+00:00', '38', "
                "'V1', '2', 270, ?, -0.085)", (LAT_OUT,))
            conn.commit()

            topo = matcher.load_topology_from_db(conn)
            self.assertEqual({b.arc_source for b in topo["38"]}, {"stops"})
            fresh, _ = matcher.load_live_vehicles(conn, "38")
            r = matcher.match_vehicle(fresh[0], topo["38"])
            self.assertEqual((r.direction, r.direction_source), ("inbound", "direction_ref"))
            self.assertEqual(r.seg_to.atco_code, "IB")
            seg_len = r.branch.chord_cum[1] - r.branch.chord_cum[0]
            self.assertAlmostEqual(r.route_arc_m, r.seg_t * seg_len)

            out = matcher.run_historical(conn, topo, ["38"])
            self.assertEqual(out["stats"].matched, 1)
            self.assertIsNone(conn.execute(
                "SELECT vehicle_journey_ref FROM vehicle_matches").fetchone()[0])
            conn.close()


if __name__ == "__main__":
    unittest.main()
