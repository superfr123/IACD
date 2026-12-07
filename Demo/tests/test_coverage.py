"""Tests for the data coverage report and the snapshot (T09).

Run from the repository root:
    python -m unittest discover -s Demo/tests -v
No network access. The database tests reuse the synthetic east-west line "38" of
test_matcher.py: bus V1 makes the outbound trip of test_arrivals.py (it leaves OA and passes
OB), bus V2 sends one report time-stamped after the fetch that brought it, and the BODS
fetches every 25 s have one 180-s gap. One Countdown prediction for V1 at OB and one
disruption.
"""
import contextlib
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Demo/
sys.path.insert(0, str(Path(__file__).resolve().parent))      # Demo/tests/

import collector  # noqa: E402
import countdown  # noqa: E402
import coverage  # noqa: E402
import matcher  # noqa: E402
import report_md  # noqa: E402
from test_matcher import LAT_OUT, add_observation, insert_topology  # noqa: E402

DAY = "2026-12-06"
V1_LONS = {"10:00:00": -0.1000, "10:00:30": -0.0995, "10:01:00": -0.0950, "10:01:30": -0.0890,
           "10:02:00": -0.0805}
# (fetch time, V1 reports in that response). The last response also carries an older report
# after a newer one was already fetched (the feed went back in time).
FETCHES = [("10:00:10", ["10:00:00"]), ("10:00:35", ["10:00:30"]), ("10:01:00", ["10:00:30"]),
           ("10:01:25", ["10:01:00"]), ("10:01:50", ["10:01:30"]), ("10:02:15", ["10:02:00"]),
           ("10:05:15", ["10:02:00"]), ("10:05:40", ["10:02:00", "10:01:30"])]


def quiet(_msg):
    pass


def sha256(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def build_db(path: Path) -> None:
    conn = countdown.open_db(path)
    insert_topology(conn)
    for hms, reports in FETCHES:
        fetched = f"{DAY}T{hms}.000Z"
        conn.execute("INSERT INTO raw_payloads (source, fetched_at, file_path) VALUES ('bods', ?, '')",
                     (fetched,))
        for rec in reports:
            add_observation(conn, fetched, "V1", f"{DAY}T{rec}+00:00", lat=LAT_OUT, lon=V1_LONS[rec])
    conn.execute("UPDATE vehicle_observations SET origin_ref = 'OA', "
                 "origin_aimed_departure = '2026-12-06T10:00:00+00:00'")
    v2 = add_observation(conn, f"{DAY}T10:00:35.000Z", "V2", f"{DAY}T10:00:50+00:00", lon=-0.085)
    conn.execute("UPDATE vehicle_observations SET vehicle_journey_ref = 'J2' WHERE id = ?", (v2,))

    # Countdown: V1 expected at OB at 10:01:20 (it passes at about 10:01:25), then an empty response.
    snap = conn.execute("INSERT INTO countdown_snapshots (fetched_at, tfl_timestamp, lines, n_predictions)"
                        " VALUES (?, ?, '38', 1)", (f"{DAY}T10:00:40.000Z", f"{DAY}T10:00:35+00:00")).lastrowid
    conn.execute("INSERT INTO countdown_predictions (snapshot_id, tfl_timestamp, line_ref, direction,"
                 " vehicle_ref, atco_code, time_to_station_s, expected_arrival)"
                 " VALUES (?, ?, '38', 'outbound', 'V1', 'OB', 45, ?)",
                 (snap, f"{DAY}T10:00:35+00:00", f"{DAY}T10:01:20+00:00"))
    conn.execute("INSERT INTO countdown_snapshots (fetched_at, tfl_timestamp, lines, n_predictions)"
                 " VALUES (?, NULL, '38', 0)", (f"{DAY}T10:05:00.000Z",))
    for hms in ("10:00:40", "10:05:40"):
        conn.execute("INSERT INTO raw_payloads (source, line_ref, fetched_at, file_path)"
                     " VALUES ('tfl_disruption', '38', ?, '')", (f"{DAY}T{hms}.000Z",))
    conn.execute("INSERT INTO line_disruptions (line_ref, category, type, description, created,"
                 " affected_stops, first_seen_at, last_seen_at) VALUES ('38', 'RealTime', 'lineInfo',"
                 " 'Diversion | via the test road', '2026-12-06T09:00:00+00:00', 'OB,OC', ?, ?)",
                 (f"{DAY}T10:00:40.000Z", f"{DAY}T10:05:40.000Z"))
    conn.commit()
    conn.close()


def match_db(path: Path) -> None:
    conn = matcher._connect(path, readonly=False)
    try:
        matcher.run_historical(conn, matcher.load_topology_from_db(conn), ["38"])
    finally:
        conn.close()


class PureTest(unittest.TestCase):
    def test_intervals_and_gaps(self):
        t = [0, 25, 50, 75, 300, 325]
        iv = coverage.intervals(t)
        self.assertEqual((iv["n"], iv["median_s"], iv["max_s"]), (6, 25.0, 225.0))
        gaps = coverage.find_gaps(t, 120)
        self.assertEqual(gaps, [{"start": "1970-01-01T00:01:15+00:00",
                                 "end": "1970-01-01T00:05:00+00:00", "s": 225.0}])
        self.assertEqual(coverage.lost_s(gaps, 25), 200.0)
        self.assertIsNone(coverage.intervals([])["median_s"])
        self.assertEqual(coverage.find_gaps([5], 1), [])

    def test_covered_by_day(self):
        # Every 25 s from 23:00 (London = UTC in December) to 00:30, then from 00:40 to 01:00.
        t0 = datetime(2026, 12, 6, 23, tzinfo=timezone.utc).timestamp()
        t = np.concatenate([np.arange(t0, t0 + 5400 + 1, 25), np.arange(t0 + 6000, t0 + 7200 + 1, 25)])
        self.assertEqual(coverage.covered_by_day(t, 120), {"2026-12-06": 3600.0, "2026-12-07": 3000.0})

    def test_copies_histogram(self):
        self.assertEqual(coverage.copies_histogram([1, 1, 2, 3, 4, 10, 11, 500]),
                         {"1": 2, "2": 1, "3": 1, "4-10": 2, ">10": 2})

    def test_report_intervals(self):
        rep = pd.DataFrame({"line_ref": ["38"] * 6, "vehicle_ref": ["V1"] * 4 + ["V2"] * 2,
                            "r": [0.0, 30.0, 90.0, 3000.0, 10.0, 40.0]})
        # 2910 s is a break in service; nothing is computed across buses.
        self.assertEqual(sorted(coverage.report_intervals(rep)), [30.0, 30.0, 60.0])

    def test_poll_intervals_match_the_collectors(self):
        self.assertEqual(coverage.BODS_POLL_S, collector.BODS_POLL_INTERVAL)
        self.assertEqual(coverage.COUNTDOWN_POLL_S, countdown.ARRIVALS_INTERVAL_S)
        self.assertEqual(coverage.DISRUPTIONS_POLL_S, countdown.DISRUPTIONS_INTERVAL_S)

    def test_report_numbers(self):
        self.assertEqual(report_md.num(12345.6, 1), "12 345,6")
        self.assertEqual(report_md.pct(0.125, 1), "12,5%")
        self.assertEqual(report_md.pct(None), "—")
        self.assertEqual(report_md.pct(float("nan")), "—")
        self.assertEqual(report_md.table(["a", "b"], [["x", "1"]])[1], "| :--- | ---: |")
        self.assertEqual(report_md.table(["a", "b"], [["x", "y"]], align="ll")[1], "| :--- | :--- |")
        self.assertEqual(json.dumps({"a": np.int64(2), "b": np.bool_(True)}, default=report_md.json_default),
                         '{"a": 2, "b": true}')


class DatabaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "bus.db"
        build_db(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_read_only_run(self):
        before = sha256(self.db)
        r = coverage.run(self.db, log=quiet)
        self.assertEqual(sha256(self.db), before)
        conn = sqlite3.connect(self.db)
        try:
            self.assertFalse(matcher._table_exists(conn, "vehicle_matches"))
        finally:
            conn.close()

        self.assertEqual(r["inputs"]["lines"], ["38"])
        self.assertEqual(r["inputs"]["fetch_source"], "raw_payloads")
        b = r["gaps"]["bods"]
        self.assertEqual((b["n"], b["median_s"]), (8, 25.0))
        self.assertEqual(b["gaps"], [{"start": f"{DAY}T10:02:15+00:00", "end": f"{DAY}T10:05:15+00:00",
                                      "s": 180.0}])
        self.assertEqual(r["volume"]["by_line"]["38"] | {"missing_days": []},
                         {"rows": 10, "reports": 6, "vehicles": 2, "trips": 2, "countdown": 1,
                          "missing_days": []})

        ts = r["timestamps"]
        self.assertEqual(ts["first_fetch"]["recorded_before_start"], 1)   # V1 at 10:00:00
        self.assertEqual(ts["first_fetch"]["overall"]["median"], 15.0)
        self.assertEqual(ts["future"], 1)                                  # V2
        self.assertEqual(ts["backwards"], {"38": 1})
        self.assertEqual(ts["copies"]["overall"]["hist"], {"1": 3, "2": 2, "3": 1, "4-10": 0, ">10": 0})
        self.assertEqual((ts["interval"]["overall"]["n"], ts["interval"]["overall"]["median"]), (4, 30.0))
        self.assertEqual(ts["countdown_lag"]["median"], 5.0)
        self.assertEqual(r["gaps"]["countdown"]["empty"], 1)
        self.assertEqual(r["gaps"]["heartbeat"]["gaps"], [])

        self.assertIsNone(r["matching"]["window_to"])
        self.assertTrue(any("Sem matching" in w for w in r["warnings"]))
        self.assertIsNone(r["countdown_pairing"])
        self.assertEqual(r["countdown_ids"]["38"]["countdown_in_bods"], 1.0)
        self.assertEqual(r["countdown_ids"]["38"]["bods_in_countdown"], 0.5)
        self.assertEqual(r["countdown_ids"]["38"]["route_stops_in_countdown"], 1 / 6)
        self.assertEqual([d["affected_stops"] for d in r["disruptions"]], [2])

    def test_matched_passages_and_countdown_pairing(self):
        match_db(self.db)
        r = coverage.run(self.db, log=quiet)
        m = r["matching"]
        self.assertEqual(m["window_to"], f"{DAY}T10:02:00+00:00")
        self.assertEqual((m["overall"]["reports"], m["overall"]["share"], m["after_window"]), (6, 1.0, 0))
        self.assertFalse(any("matching" in w for w in r["warnings"]))
        p = r["passages"]["by_line"]["38"]
        self.assertEqual((p["trips"], p["trips_with_passages"], p["passages"], p["departures"]), (2, 1, 1, 1))
        self.assertEqual(p["per_trip"]["median"], 1.0)                    # V2's one-report trip left out
        pair = r["countdown_pairing"]["overall"]
        self.assertEqual((pair["passages"], pair["fresh"], pair["within_30min"]), (1, 1.0, 1.0))
        self.assertAlmostEqual(pair["median_age_s"], 50.0, delta=2)        # passage ≈ 10:01:25
        self.assertLess(pair["last_abs_error_s"], 10.0)

        markdown = coverage.report_markdown(r)
        self.assertIn("# Cobertura dos dados recolhidos (T09)", markdown)
        self.assertIn("Diversion / via the test road", markdown)        # | escaped in the table

    def test_snapshot(self):
        before = sha256(self.db)
        snap_dir = Path(self.tmp.name) / "snapshots"
        dst, info = coverage.make_snapshot(self.db, snap_dir, log=quiet)
        self.assertEqual(sha256(self.db), before)                        # source untouched
        self.assertEqual(info["sha256"], sha256(dst))
        self.assertEqual((snap_dir / info["sha256_file"]).read_text(encoding="utf-8"),
                         f"{info['sha256']}  {dst.name}\n")
        self.assertEqual(info["matcher"]["matched"], 6)
        self.assertEqual((info["arrivals"]["passages"], info["arrivals"]["departures"]), (1, 1))

        r = coverage.run(dst, snapshot=info, log=quiet)
        self.assertEqual(sha256(dst), info["sha256"])                     # reading keeps the hash
        self.assertEqual(r["matching"]["after_window"], 0)
        self.assertEqual(r["inputs"]["tables"]["observed_arrivals"], 2)
        self.assertIn(info["sha256"], coverage.report_markdown(r))

    def test_main_writes_the_report(self):
        out_dir = Path(self.tmp.name) / "reports"
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(coverage.main(["--db", str(self.db), "--out-dir", str(out_dir)]), 0)
        self.assertIn("## 1. Resumo face ao critério", out.getvalue())
        (md,), (js,) = out_dir.glob("coverage_*.md"), out_dir.glob("coverage_*.json")
        data = json.loads(js.read_text(encoding="utf-8"))
        self.assertEqual(data["coverage_version"], coverage.COVERAGE_VERSION)
        self.assertEqual(data["summary"]["reports"], 6)
        self.assertTrue(md.read_text(encoding="utf-8").startswith("# Cobertura"))


if __name__ == "__main__":
    unittest.main()
