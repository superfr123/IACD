"""Tests for the data contract (T02) and the collector's ingestion changes.

Run from the repository root:
    python -m unittest discover -s Demo/tests -v
No network access: BODS payloads are small inline samples.
"""
import gzip
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Demo/

import collector  # noqa: E402
from contract import env_seconds, staleness_s, tfl_direction  # noqa: E402

SIRI_SAMPLE = b"""<?xml version="1.0" encoding="UTF-8"?>
<Siri xmlns="http://www.siri.org.uk/siri" version="2.0">
 <ServiceDelivery><VehicleMonitoringDelivery>
  <VehicleActivity>
   <RecordedAtTime>2026-10-30T14:40:11+00:00</RecordedAtTime>
   <MonitoredVehicleJourney>
    <LineRef>158</LineRef>
    <DirectionRef>2</DirectionRef>
    <PublishedLineName>38</PublishedLineName>
    <OperatorRef>TFLO</OperatorRef>
    <OriginRef>490014050D</OriginRef>
    <DestinationRef>490009644G</DestinationRef>
    <DestinationName>Hackney Central / Mare Street</DestinationName>
    <OriginAimedDepartureTime>2026-10-30T14:46:00+00:00</OriginAimedDepartureTime>
    <VehicleLocation><Longitude>-0.134556</Longitude><Latitude>51.50926</Latitude></VehicleLocation>
    <Bearing>315</Bearing>
    <VehicleJourneyRef>540682</VehicleJourneyRef>
    <VehicleRef>LTZ1354</VehicleRef>
   </MonitoredVehicleJourney>
  </VehicleActivity>
  <VehicleActivity>
   <RecordedAtTime>2026-10-30T14:40:20+00:00</RecordedAtTime>
   <MonitoredVehicleJourney>
    <DirectionRef>1</DirectionRef>
    <PublishedLineName>W6</PublishedLineName>
    <VehicleLocation><Longitude>-0.08</Longitude><Latitude>51.62</Latitude></VehicleLocation>
    <VehicleRef>OTHER1</VehicleRef>
   </MonitoredVehicleJourney>
  </VehicleActivity>
 </VehicleMonitoringDelivery></ServiceDelivery>
</Siri>"""

OLD_SCHEMA = """
CREATE TABLE raw_payloads (
    id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, line_ref TEXT,
    direction TEXT, fetched_at TEXT NOT NULL, file_path TEXT NOT NULL,
    byte_size INTEGER, content_type TEXT);
CREATE TABLE vehicle_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT, fetched_at TEXT NOT NULL, recorded_at TEXT,
    line_ref TEXT, published_line_name TEXT, vehicle_ref TEXT, operator_ref TEXT,
    direction_ref TEXT, destination_name TEXT, bearing REAL, latitude REAL,
    longitude REAL, raw_payload_id INTEGER REFERENCES raw_payloads(id));
"""


class ContractTest(unittest.TestCase):
    def test_direction_mapping(self):
        self.assertEqual(tfl_direction("1"), "outbound")
        self.assertEqual(tfl_direction("2"), "inbound")
        self.assertEqual(tfl_direction(" Inbound "), "inbound")
        self.assertIsNone(tfl_direction(None))
        self.assertIsNone(tfl_direction("3"))

    def test_staleness(self):
        self.assertEqual(staleness_s("2026-10-30T14:41:00.000Z", "2026-10-30T14:40:00+00:00"), 60.0)
        self.assertIsNone(staleness_s("2026-10-30T14:41:00Z", None))

    def test_env_seconds(self):
        """Polling intervals from the environment (NFR-02): default, override, floor."""
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("IACD_TEST_INTERVAL", None)
            self.assertEqual(env_seconds("IACD_TEST_INTERVAL", 25, 10), 25.0)
        for raw, expected in (("", 25.0), (" 40 ", 40.0), ("10", 10.0)):
            with mock.patch.dict(os.environ, {"IACD_TEST_INTERVAL": raw}):
                self.assertEqual(env_seconds("IACD_TEST_INTERVAL", 25, 10), expected)
        for raw in ("9.5", "abc", "nan", "-1"):
            with mock.patch.dict(os.environ, {"IACD_TEST_INTERVAL": raw}):
                with self.assertRaises(ValueError):
                    env_seconds("IACD_TEST_INTERVAL", 25, 10)

    def test_collector_refuses_too_short_interval(self):
        env = {"BODS_POLL_INTERVAL_S": "2"}
        with mock.patch.dict(os.environ, env), mock.patch.object(collector, "BODS_API_KEY", "x"), \
                mock.patch.object(sys, "argv", ["collector.py"]), \
                mock.patch.object(collector, "open_db") as open_db:
            self.assertEqual(collector.main(), 2)
            open_db.assert_not_called()


class ParseTest(unittest.TestCase):
    def test_corrupt_frames_are_skipped(self):
        """NFR-03: malformed XML gives no rows; a report without coordinates is dropped."""
        self.assertEqual(collector.parse_bods_vehicles(b"<Siri><broken"), [])
        no_position = SIRI_SAMPLE.replace(
            b"<VehicleLocation><Longitude>-0.08</Longitude><Latitude>51.62</Latitude></VehicleLocation>",
            b"<VehicleLocation><Longitude></Longitude></VehicleLocation>")
        vehicles = collector.parse_bods_vehicles(no_position)
        self.assertEqual([v["vehicle_ref"] for v in vehicles], ["LTZ1354"])

    def test_trip_fields_parsed(self):
        vehicles = collector.parse_bods_vehicles(SIRI_SAMPLE)
        self.assertEqual(len(vehicles), 2)
        v = vehicles[0]
        self.assertEqual(v["published_line_name"], "38")
        self.assertEqual(v["direction_ref"], "2")
        self.assertEqual(v["direction"], "inbound")
        self.assertEqual(v["vehicle_journey_ref"], "540682")
        self.assertEqual(v["origin_ref"], "490014050D")
        self.assertEqual(v["destination_ref"], "490009644G")
        self.assertEqual(v["origin_aimed_departure"], "2026-10-30T14:46:00+00:00")
        # Missing optional fields stay None rather than failing the parse.
        self.assertIsNone(vehicles[1]["vehicle_journey_ref"])


class StorageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self._raw_dir = collector.RAW_DIR
        collector.RAW_DIR = self.dir / "raw"

    def tearDown(self):
        collector.RAW_DIR = self._raw_dir
        self.tmp.cleanup()

    def test_migration_adds_columns_and_direction(self):
        db = self.dir / "old.db"
        conn = sqlite3.connect(str(db))
        conn.executescript(OLD_SCHEMA)
        conn.execute(
            "INSERT INTO vehicle_observations (fetched_at, recorded_at, line_ref, "
            "vehicle_ref, direction_ref) VALUES ('t', 'r', '38', 'V1', '2')")
        conn.commit()
        conn.close()

        conn = collector.open_db(db)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(vehicle_observations)")}
        for c in collector.VEHICLE_OBS_ADDED_COLUMNS:
            self.assertIn(c, cols)
        self.assertEqual(
            conn.execute("SELECT direction FROM vehicle_observations").fetchone()[0], "inbound")
        conn.close()
        # Running it again is harmless.
        collector.open_db(db).close()

    def test_shortened_route_drops_old_stops(self):
        def payload(n_stops, n_branches=1):
            line = "[[[-0.10,51.50],[-0.11,51.51],[-0.12,51.52]]]"
            return {
                "stopPointSequences": [
                    {"stopPoint": [{"id": f"490{b}{i:03d}", "name": f"S{i}",
                                    "lat": 51.50 + i * 0.01, "lon": -0.10 - i * 0.01}
                                   for i in range(n_stops)]}
                    for b in range(n_branches)],
                "lineStrings": [line] * n_branches,
            }

        conn = collector.open_db(self.dir / "topo.db")
        collector.store_route_sequence(conn, "38", "outbound", payload(5, n_branches=2), "t1")
        collector.store_route_sequence(conn, "38", "outbound", payload(3), "t2")
        rows = conn.execute(
            "SELECT branch_index, sequence_order FROM route_stops ORDER BY 1, 2").fetchall()
        self.assertEqual([tuple(r) for r in rows], [(0, 0), (0, 1), (0, 2)])
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM route_geometry WHERE branch_index = 1").fetchone()[0], 0)
        # An empty payload (e.g. a failed fetch) must not wipe the topology.
        collector.store_route_sequence(conn, "38", "outbound", {}, "t3")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM route_stops").fetchone()[0], 3)
        conn.close()

    def test_raw_modes(self):
        p = collector._persist_raw("a.xml", b"<x/>", "full")
        self.assertEqual(p.read_bytes(), b"<x/>")
        g = collector._persist_raw("b.xml", b"<y/>", "gzip")
        self.assertTrue(g.name.endswith(".xml.gz"))
        self.assertEqual(gzip.decompress(g.read_bytes()), b"<y/>")
        self.assertEqual(collector._read_raw(g), b"<y/>")
        self.assertIsNone(collector._persist_raw("c.xml", b"<z/>", "none"))
        self.assertFalse((collector.RAW_DIR / "c.xml").exists())

    def test_retry_backoff(self):
        self.assertEqual([collector.retry_interval(25, n) for n in range(6)],
                         [25, 50, 100, 200, 300, 300])
        self.assertEqual(collector.retry_interval(600, 4), 600)

    def test_prune_raw_archive(self):
        now = 1765152000.0
        old = collector._persist_raw("bods_tflo_old.xml", b"<x/>", "gzip")
        fresh = collector._persist_raw("tfl_arrivals_new.json", b"[]", "gzip")
        topology = collector._persist_raw("tfl_sequence_38_inbound.json", b"{}", "full")
        for path, age in ((old, 15), (fresh, 1), (topology, 20)):
            os.utime(path, (now - age * 86400, now - age * 86400))
        self.assertEqual(collector.prune_raw_archive(0, now), 0)
        self.assertTrue(old.exists())
        self.assertEqual(collector.prune_raw_archive(14, now), 1)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(topology.exists())

    def test_backfill_from_gzipped_raw(self):
        conn = collector.open_db(self.dir / "new.db")
        path = collector._persist_raw("bods_tflo_x.xml", SIRI_SAMPLE, "gzip")
        raw_id = conn.execute(
            "INSERT INTO raw_payloads (source, fetched_at, file_path) VALUES ('bods', 't', ?)",
            (str(path),)).lastrowid
        conn.execute(
            "INSERT INTO vehicle_observations (fetched_at, recorded_at, line_ref, "
            "vehicle_ref, direction_ref, raw_payload_id) VALUES (?, ?, ?, ?, ?, ?)",
            ("t", "2026-10-30T14:40:11+00:00", "38", "LTZ1354", "2", raw_id))
        conn.commit()

        stats = collector.backfill_from_raw(conn)
        self.assertEqual(stats["rows_updated"], 1)
        row = conn.execute(
            "SELECT direction, vehicle_journey_ref, origin_aimed_departure "
            "FROM vehicle_observations").fetchone()
        self.assertEqual(tuple(row), ("inbound", "540682", "2026-10-30T14:46:00+00:00"))
        conn.close()


if __name__ == "__main__":
    unittest.main()
