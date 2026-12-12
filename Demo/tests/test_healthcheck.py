"""Tests for the Docker health checks (T15).

Run from the repository root:
    python -m unittest discover -s Demo/tests -v
No network access.
"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Demo/

import countdown  # noqa: E402
import healthcheck  # noqa: E402

NOW = datetime(2026, 12, 6, 20, 0, 0, tzinfo=timezone.utc)


class HealthcheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "bus.db"

    def tearDown(self):
        self.tmp.cleanup()

    def _db_with(self, bods_at=None, snapshot_at=None):
        conn = countdown.open_db(self.db)   # collector tables plus Countdown tables
        if bods_at:
            conn.execute("INSERT INTO raw_payloads (source, fetched_at, file_path) "
                         "VALUES ('bods', ?, '')", (bods_at,))
        if snapshot_at:
            conn.execute("INSERT INTO countdown_snapshots (fetched_at, lines, n_predictions) "
                         "VALUES (?, '38', 1)", (snapshot_at,))
        conn.commit()
        conn.close()

    def test_fresh_writes_are_healthy(self):
        self._db_with(bods_at="2026-12-06T19:59:30.000Z", snapshot_at="2026-12-06T19:57:00.000Z")
        self.assertTrue(healthcheck.check("collector", self.db, NOW)[0])
        self.assertTrue(healthcheck.check("countdown", self.db, NOW)[0])

    def test_old_writes_are_unhealthy(self):
        self._db_with(bods_at="2026-12-06T19:58:00.000Z", snapshot_at="2026-12-06T19:54:00.000Z")
        ok, reason = healthcheck.check("collector", self.db, NOW)
        self.assertFalse(ok)
        self.assertIn("120 s ago", reason)
        self.assertFalse(healthcheck.check("countdown", self.db, NOW)[0])

    def test_only_bods_fetches_count_for_the_collector(self):
        self._db_with()
        conn = countdown.open_db(self.db)
        conn.execute("INSERT INTO raw_payloads (source, fetched_at, file_path) "
                     "VALUES ('tfl_arrivals', '2026-12-06T19:59:50.000Z', '')")
        conn.commit()
        conn.close()
        self.assertFalse(healthcheck.check("collector", self.db, NOW)[0])

    def test_empty_or_missing_database_is_unhealthy(self):
        self.assertFalse(healthcheck.check("collector", self.db, NOW)[0])   # no file
        self._db_with()                                                       # no rows
        self.assertEqual(healthcheck.check("countdown", self.db, NOW),
                         (False, "countdown: nothing written yet"))

    def test_missing_table_is_unhealthy(self):
        import sqlite3
        sqlite3.connect(self.db).close()   # empty database file, no tables
        ok, reason = healthcheck.check("countdown", self.db, NOW)
        self.assertFalse(ok)
        self.assertIn("no such table", reason)


class WorkerHealthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "worker_status.json"

    def tearDown(self):
        self.tmp.cleanup()

    def status(self, **kw):
        base = {"state": "running", "last_cycle_at": "2026-12-06T19:59:50+00:00",
                "models": "eta-x+risk-y", "post_ok": True}
        self.path.write_text(json.dumps({**base, **kw}), encoding="utf-8")
        return healthcheck.check_worker(self.path, NOW)

    def test_recent_cycle_with_models_is_healthy(self):
        self.assertEqual(self.status(), (True, "worker: last cycle 10 s ago (running)"))
        self.assertTrue(self.status(post_ok=None)[0])          # nothing to post (night)
        self.assertEqual(self.status(state="db_error"), (False, "worker: db_error"))
        self.assertEqual(self.status(state="api_error", post_ok=None), (False, "worker: api_error"))
        self.assertEqual(self.status(state="db_error", models=None), (False, "worker: db_error"))

    def test_unhealthy_states(self):
        self.assertFalse(healthcheck.check_worker(self.path, NOW)[0])        # no file
        self.assertEqual(self.status(last_cycle_at="2026-12-06T19:57:00+00:00")[1],
                         "worker: last cycle 180 s ago (limit 120 s)")
        self.assertEqual(self.status(models=None, state="waiting_for_models")[1],
                         "worker: waiting_for_models")
        self.assertEqual(self.status(post_ok=False, last_error="HTTP 503")[1],
                         "worker: last post failed: HTTP 503")
        self.path.write_text("{", encoding="utf-8")
        self.assertFalse(healthcheck.check_worker(self.path, NOW)[0])


if __name__ == "__main__":
    unittest.main()
