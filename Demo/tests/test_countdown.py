"""Tests for the Countdown and disruptions logger (T04).

Run from the repository root:
    python -m unittest discover -s Demo/tests -v
No network access: payloads are trimmed copies of real TfL responses (2026-12-06).
"""
import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Demo/

import collector  # noqa: E402
import countdown  # noqa: E402


def prediction(vehicle, stop, timestamp, tts, line="158", direction="inbound"):
    return {"id": "-301497970", "vehicleId": vehicle, "naptanId": stop, "lineId": line,
            "lineName": line, "direction": direction, "tripId": "48642",
            "destinationName": "Chingford Mount", "timestamp": timestamp,
            "timeToStation": tts, "expectedArrival": "2026-12-06T18:32:13Z"}


ARRIVALS = [prediction("LT63UKD", "490000136B", "2026-12-06T18:17:58.3505957Z", 895),
            prediction("LTZ1354", "490009644G", "2026-12-06T18:17:58.3505957Z", 120,
                       line="38", direction="outbound")]

DISRUPTION = {"category": "RealTime", "type": "lineInfo",
              "description": "MARE STREET, E8 - ROUTE 38 is on diversion due to a gas leak.",
              "created": "2026-12-01T13:20:00Z", "lastUpdate": "2026-12-01T13:22:00Z",
              "affectedRoutes": [], "affectedStops": [{"naptanId": "490009644G"}]}


class CountdownTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._raw_dir = collector.RAW_DIR
        collector.RAW_DIR = Path(self.tmp.name) / "raw"
        self.conn = countdown.open_db(Path(self.tmp.name) / "bus.db")

    def tearDown(self):
        self.conn.close()
        collector.RAW_DIR = self._raw_dir
        self.tmp.cleanup()

    def store(self, data, fetched_at="2026-12-06T18:18:05.000Z"):
        content = json.dumps(data).encode()
        return countdown.store_arrivals(self.conn, content, data, fetched_at, ["38", "73", "158"])

    def test_arrivals_stored_with_contract_formats(self):
        snapshot_id = self.store(ARRIVALS)
        self.assertIsNotNone(snapshot_id)
        rows = self.conn.execute(
            "SELECT tfl_timestamp, line_ref, direction, vehicle_ref, atco_code, "
            "time_to_station_s, expected_arrival FROM countdown_predictions ORDER BY id").fetchall()
        self.assertEqual([tuple(r) for r in rows], [
            ("2026-12-06T18:17:58+00:00", "158", "inbound", "LT63UKD", "490000136B", 895,
             "2026-12-06T18:32:13+00:00"),
            ("2026-12-06T18:17:58+00:00", "38", "outbound", "LTZ1354", "490009644G", 120,
             "2026-12-06T18:32:13+00:00"),
        ])
        path = self.conn.execute(
            "SELECT r.file_path FROM countdown_snapshots s JOIN raw_payloads r "
            "ON r.id = s.raw_payload_id WHERE s.id = ?", (snapshot_id,)).fetchone()[0]
        self.assertEqual(json.loads(gzip.decompress(Path(path).read_bytes())), ARRIVALS)

    def test_cached_response_is_not_stored_twice(self):
        self.assertIsNotNone(self.store(ARRIVALS))
        self.assertIsNone(self.store(ARRIVALS, fetched_at="2026-12-06T18:18:35.000Z"))
        newer = [dict(p, timestamp="2026-12-06T18:18:58.1Z") for p in ARRIVALS]
        self.assertIsNotNone(self.store(newer, fetched_at="2026-12-06T18:19:05.000Z"))
        # An older cached copy served after a newer one (seen live on 2026-12-06).
        self.assertIsNone(self.store(ARRIVALS, fetched_at="2026-12-06T18:19:35.000Z"))
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM countdown_snapshots").fetchone()[0], 2)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM countdown_predictions").fetchone()[0], 4)

    def test_empty_response_is_recorded_without_raw_file(self):
        self.store([])
        snap = self.conn.execute(
            "SELECT tfl_timestamp, n_predictions, raw_payload_id FROM countdown_snapshots").fetchone()
        self.assertEqual(tuple(snap[:2]), (None, 0))
        self.assertEqual(self.conn.execute(
            "SELECT file_path FROM raw_payloads WHERE id = ?", (snap[2],)).fetchone()[0], "")

    def test_disruption_kept_once_with_first_and_last_seen(self):
        listed, new = countdown.store_disruptions(
            self.conn, "38", b"[...]", [DISRUPTION, {"description": ""}], "2026-12-06T18:00:00.000Z")
        self.assertEqual((listed, new), (1, 1))
        updated = dict(DISRUPTION, lastUpdate="2026-12-06T18:04:00Z")
        listed, new = countdown.store_disruptions(
            self.conn, "38", b"[...]", [updated], "2026-12-06T18:05:00.000Z")
        self.assertEqual((listed, new), (1, 0))
        # The same text listed for another line is a separate row.
        countdown.store_disruptions(self.conn, "73", b"[...]", [DISRUPTION], "2026-12-06T18:05:01.000Z")

        rows = self.conn.execute(
            "SELECT line_ref, created, last_update, affected_stops, first_seen_at, last_seen_at "
            "FROM line_disruptions ORDER BY id").fetchall()
        self.assertEqual(tuple(rows[0]), (
            "38", "2026-12-01T13:20:00+00:00", "2026-12-06T18:04:00+00:00", "490009644G",
            "2026-12-06T18:00:00.000Z", "2026-12-06T18:05:00.000Z"))
        self.assertEqual([r[0] for r in rows], ["38", "73"])
        # Every poll is logged, so "no disruption" can be told apart from "not polled".
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM raw_payloads WHERE source = 'tfl_disruption'").fetchone()[0], 3)

    def test_intervals_from_environment(self):
        """NFR-02: the polling intervals come from the environment; too short stops the start."""
        from unittest import mock
        with mock.patch.dict("os.environ", {"COUNTDOWN_INTERVAL_S": "5"}), \
                mock.patch.object(countdown, "open_db") as open_db:
            self.assertEqual(countdown.main([]), 2)
            open_db.assert_not_called()
        polls = []
        with mock.patch.dict("os.environ", {"COUNTDOWN_INTERVAL_S": "45",
                                            "DISRUPTIONS_INTERVAL_S": "600"}), \
                mock.patch.object(countdown, "open_db"), \
                mock.patch.object(countdown, "poll_arrivals", lambda *a: polls.append("a")), \
                mock.patch.object(countdown, "poll_disruptions", lambda *a: polls.append("d")), \
                self.assertLogs("countdown", "INFO") as logs:
            self.assertEqual(countdown.main(["--once"]), 0)
        self.assertEqual(polls, ["a", "d"])
        self.assertTrue(any("every 45s, disruptions every 600s" in m for m in logs.output))


if __name__ == "__main__":
    unittest.main()
