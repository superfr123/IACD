"""Tests for the end-to-end validation report (T20): latency, episodes, freshness probe,
quotas, secrets and settings.

Run from the repository root:
    python -m unittest discover -s Demo/tests -v
No Docker and no network: the stack is a fake Compose object, the API a fake GET, and the
secrets check runs on a temporary git repository with a made-up key.
"""
import contextlib
import io
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Demo/

import validation  # noqa: E402

T0 = 1_765_152_000.0          # 2025-12-08 00:00:00 UTC; only differences matter


def ts(t: float, z: bool = False) -> str:
    s = validation.iso(t)
    return s.replace("+00:00", "Z") if z else s


def pred_row(obs, vehicle, line, t_pred, fetch_s, gps_s, n=5):
    """One PRED_SQL row: the report was fetched fetch_s and recorded gps_s before storage."""
    return [str(obs), vehicle, line, ts(t_pred), ts(t_pred - fetch_s, z=True), ts(t_pred - gps_s), n]


def sample_rows():
    """Two buses posted every 50 s for 25 min; one slow cycle at T0+300 (worker restart)."""
    rows, obs = [], 0
    for k in range(30):
        t = T0 + 50 * k
        slow = (k == 6)
        for vehicle, line in (("V1", "38"), ("V2", "158")):
            obs += 1
            rows.append(pred_row(obs, vehicle, line, t, 120.0 if slow else 8.0, 35.0))
    return rows


class HelpersTest(unittest.TestCase):
    def test_to_epoch_mixed_formats_and_missing(self):
        v = validation.to_epoch(["2026-12-07T15:13:02.286Z", "2026-12-07T15:13:02+00:00", None, ""])
        self.assertAlmostEqual(v[0] - v[1], 0.286, places=3)
        self.assertTrue(np.isnan(v[2]) and np.isnan(v[3]))

    def test_docker_log_lines_and_starts(self):
        text = ("2026-12-07T22:38:29.123456789Z 2026-12-07T22:38:29Z worker t17.1: database /data/bus_data.db\n"
                "2026-12-07T22:38:40.000000001Z cycle 1 running 0.1 s\n"
                "not a log line\n")
        lines = validation.log_lines(text)
        self.assertAlmostEqual(lines[0][0], validation.to_epoch(["2026-12-07T22:38:29.123456Z"])[0], places=5)
        self.assertIsNone(lines[2][0])
        starts = validation.find_starts({"worker": text, "api": "2026-12-07T22:13:14.5Z INFO:     Application startup complete."})
        self.assertEqual([s for _, s in starts], ["api", "worker"])

    def test_log_excerpt_keeps_errors_and_tail(self):
        lines = [f"2026-12-07T10:00:{i:02d}Z cycle {i} running" for i in range(30)]
        lines[5] += " | PostError: HTTP 500"
        out, kept = validation.log_excerpt("\n".join(lines), tail=3)
        self.assertEqual(kept, 1)
        self.assertIn("PostError", out[0])
        self.assertEqual(out[1], "…")
        self.assertEqual(len(out), 5)

    def test_redact(self):
        text = ('GET /feed?api_key=abcdefgh1234&x=1 | Authorization: Token abcdEFGH5678xyz\n'
                'headers {"X-API-Key": "qwertyuiop123"} | raw s3cretValue99 | token budget ok')
        out = validation.redact(text, ["s3cretValue99", "short", ""])
        for secret in ("abcdefgh1234", "abcdEFGH5678xyz", "qwertyuiop123", "s3cretValue99"):
            self.assertNotIn(secret, out)
        self.assertIn("api_key=<redacted>&x=1", out)
        self.assertIn("token budget ok", out)

    def test_collector_errors(self):
        text = ("2026-12-07T20:15:56.1Z 2026-12-07T20:15:56Z | ERROR | collector | BODS network error: x\n"
                "2026-12-07T20:16:21.1Z 2026-12-07T20:16:21Z | ERROR | collector | BODS HTTP 429\n"
                "2026-12-07T20:16:46.1Z 2026-12-07T20:16:46Z | ERROR | collector | BODS network error: y\n")
        errs = validation.collector_errors(text)
        self.assertEqual(errs["bods_network"]["n"], 2)
        self.assertEqual(errs["bods_network"]["last"], "2026-12-07T20:16:46+00:00")
        self.assertEqual(errs["bods_http_429"]["n"], 1)


class LatencyTest(unittest.TestCase):
    def test_summary_by_line_and_verdict(self):
        lat = validation.latency_analysis(sample_rows())
        self.assertEqual(lat["reports"], 60)
        self.assertEqual(lat["predictions"], 300)
        self.assertEqual(lat["cycles"], 30)
        self.assertEqual(lat["fetch"]["over_target"], 2)
        self.assertAlmostEqual(lat["fetch"]["share_le_target"], 58 / 60)
        self.assertTrue(lat["meets_target"])            # 2 of 60 over 30 s
        self.assertEqual([x["key"] for x in lat["by_line"]], ["38", "158"])
        self.assertAlmostEqual(lat["gps"]["p50"], 35.0)
        self.assertAlmostEqual(lat["update_interval"]["p50"], 50.0)

    def test_target_missed(self):
        rows = [pred_row(i, f"V{i}", "73", T0 + i, 40.0, 70.0) for i in range(10)]
        lat = validation.latency_analysis(rows)
        self.assertFalse(lat["meets_target"])

    def test_posting_gaps(self):
        """Time with the worker posting, and the breaks (worker stopped) listed apart."""
        covered, gaps = validation.posting_gaps(T0 + np.array([0, 10, 20, 20, 1000, 1010.0]))
        self.assertAlmostEqual(covered, 30 / 3600)
        self.assertEqual(len(gaps), 1)
        self.assertAlmostEqual(gaps[0]["s"], 980.0)
        self.assertEqual(gaps[0]["from"], ts(T0 + 20))
        md = validation.report_markdown({"version": "t", "generated_at": ts(T0), "project": "iacd", "hours": 1,
                                         "since": ts(T0), "api_url": "http://x", "target_s": 30,
                                         "predictions_source": "p", "host_db": None, "warnings": [],
                                         "latency": validation.latency_analysis(
                                             [pred_row(1, "V1", "38", T0, 8, 30),
                                              pred_row(2, "V1", "38", T0 + 30, 8, 30),
                                              pred_row(3, "V1", "38", T0 + 30 + 7.3 * 3600, 8, 30)])})
        self.assertIn("com envios durante 0,0 h", md)
        self.assertIn("(7,3 h)", md)

    def test_episode_with_cause(self):
        starts = [(T0 + 280, "worker"), (T0 - 3600, "api")]
        eps = validation.latency_analysis(sample_rows(), starts=starts)["episodes"]
        self.assertEqual(len(eps), 1)
        self.assertEqual((eps[0]["cycles"], eps[0]["reports_over"], eps[0]["reports"]), (1, 2, 2))
        self.assertEqual(eps[0]["cause"]["service"], "worker")
        self.assertAlmostEqual(eps[0]["cause"]["before_s"], 20.0)

    def test_episodes_merge_within_five_minutes(self):
        rows = [pred_row(1, "V1", "38", T0, 90, 120), pred_row(2, "V1", "38", T0 + 200, 90, 120),
                pred_row(3, "V1", "38", T0 + 700, 90, 120), pred_row(4, "V1", "38", T0 + 750, 5, 30)]
        eps = validation.episodes(validation.latency_frame(rows))
        self.assertEqual([e["cycles"] for e in eps], [2, 1])
        self.assertIsNone(eps[0]["cause"])


class ProbeTest(unittest.TestCase):
    def test_ages_and_coverage(self):
        now = [T0 + 1000.0]
        latest = [{"vehicle_id": "V1", "freshness_s": 12.0, "recorded_at": ts(T0 + 950)},
                  {"vehicle_id": "V1", "freshness_s": 12.0, "recorded_at": ts(T0 + 950)},  # next stop
                  {"vehicle_id": "V2", "freshness_s": 30.0, "recorded_at": ts(T0 + 900)}]
        live = [{"vehicle_ref": "V1"}, {"vehicle_ref": "V2"}, {"vehicle_ref": "V3"}, {"vehicle_ref": "V4"}]

        def get(url):
            return latest if url.endswith("/predictions/latest") else live

        def sleep(s):
            now[0] += s
        out = validation.probe_api("http://api", duration_s=20, every_s=10, get=get, sleep=sleep,
                                   clock=lambda: now[0])
        self.assertEqual(out["samples"], 3)
        self.assertEqual(out["prediction_age"]["n"], 6)
        self.assertAlmostEqual(out["prediction_age"]["max"], 30.0)
        self.assertAlmostEqual(out["coverage"], 0.5)
        self.assertAlmostEqual(out["gps_age"]["p50"], 85.0)   # 50, 60, 70 for V1; 100, 110, 120 for V2

    def test_unreachable_api_is_a_result(self):
        def get(url):
            raise ConnectionError("refused")
        out = validation.probe_api("http://api", 0, 10, get=get, sleep=lambda s: None, clock=lambda: T0)
        self.assertEqual((out["samples"], out["errors"]), (0, 1))
        self.assertIsNone(out["coverage"])


class QuotaTest(unittest.TestCase):
    def test_pollers_in_and_out_of_phase(self):
        a = T0 + 25.0 * np.arange(100)
        same_phase = validation.combined({"host": a, "compose": a + 1.0})
        self.assertEqual(same_phase["pollers"], 2)
        self.assertAlmostEqual(same_phase["share_under_min_gap"], 98 / 197)   # overlap only
        self.assertAlmostEqual(same_phase["min_gap_s"], 1.0)
        apart = validation.combined({"host": a, "compose": a + 12.5})
        self.assertEqual(apart["under_min_gap"], 0)
        self.assertAlmostEqual(apart["per_min"], 4.8, places=1)
        one = validation.poller(a)
        self.assertAlmostEqual(one["per_min"], 2.4)
        self.assertAlmostEqual(one["median_s"], 25.0)

    def test_tfl_usage(self):
        u = validation.tfl_usage({"tfl_disruption": 864, "tfl_arrivals": 2000, "tfl": 6}, 24 * 3600)
        self.assertAlmostEqual(u["disruptions_per_min"], 0.6)
        self.assertAlmostEqual(u["total_per_min"], 2.6 + 6 / 1440)
        self.assertAlmostEqual(u["share_of_anonymous_limit"], u["total_per_min"] / 50)
        self.assertTrue(u["countdown_active"])
        off = validation.tfl_usage({"tfl_disruption": 864, "tfl": 6}, 24 * 3600)   # VM: no Countdown
        self.assertFalse(off["countdown_active"])
        self.assertEqual(off["countdown_per_min"], 0.0)
        self.assertAlmostEqual(off["total_per_min"], 0.6 + 6 / 1440)


class SqlTest(unittest.TestCase):
    def test_postgres_remote_query_and_secret(self):
        from unittest import mock
        import os
        import storage
        conn = mock.Mock()
        conn.execute.return_value = [("x", 1)]
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"IACD_DB_BACKEND": "postgres"}), \
                mock.patch.object(storage, "connect_postgres", return_value=conn) as connect, \
                contextlib.redirect_stdout(buf):
            exec(validation.remote_sql_code("unused", {"rows": ("SELECT ?, ?", ["x", 1])}), {})
        self.assertEqual(json.loads(buf.getvalue()), {"rows": [["x", 1]]})
        connect.assert_called_once_with(readonly=True)
        conn.rollback.assert_called_once()
        conn.close.assert_called_once()
        config = {"services": {"postgres": {"environment": {"POSTGRES_PASSWORD": "private-test-secret"}}}}
        self.assertNotIn("private-test-secret", json.dumps(validation.settings_table(config)))
        self.assertEqual(validation.settings_table(config)[0]["environment"]["POSTGRES_PASSWORD"], "definida")

    def test_remote_code_matches_local_query(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "p.db"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE t (a TEXT, b INTEGER)")
            conn.executemany("INSERT INTO t VALUES (?, ?)", [("x", 1), ("y", 2)])
            conn.commit()
            conn.close()
            queries = {"rows": ("SELECT a, b FROM t WHERE b >= ? ORDER BY a", [1]),
                       "bad": ("SELECT * FROM missing", [])}
            local = validation.local_sql(db, queries)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                exec(validation.remote_sql_code(db.as_posix(), queries), {})
            self.assertEqual(json.loads(buf.getvalue()), local)
            self.assertEqual(local["rows"], [["x", 1], ["y", 2]])
            self.assertIn("error", local["bad"])
            with self.assertRaises(RuntimeError):
                validation._rows(local, "bad")

    def test_compose_python_reads_last_json_line(self):
        calls = []

        def runner(cmd, **kw):
            calls.append((cmd, kw.get("input")))
            return subprocess.CompletedProcess(cmd, 0, stdout='warning\n{"ok": 1}\n', stderr="")
        stack = validation.Compose("iacd-x", runner=runner)
        self.assertEqual(stack.python("api", "print(1)"), {"ok": 1})
        self.assertEqual(calls[0][0][:6], ["docker", "compose", "-p", "iacd-x", "exec", "-T"])
        self.assertEqual(calls[0][1], "print(1)")

        def failing(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="service not running")
        with self.assertRaises(validation.ComposeError):
            validation.Compose(runner=failing).python("api", "x")

    def test_parse_ps_both_formats(self):
        line = '{"Service": "api", "State": "running"}\n{"Service": "worker", "State": "exited"}'
        self.assertEqual([s["Service"] for s in validation.parse_ps(line)], ["api", "worker"])
        self.assertEqual(validation.parse_ps('[{"Service": "api"}]'), [{"Service": "api"}])
        self.assertEqual(validation.parse_ps(""), [])


FAKE_KEY = "fakeBodsKey0123456789abcdefABCDEF"


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


@unittest.skipIf(shutil.which("git") is None, "git not installed")
class SecretsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        git(self.repo, "init", "-q")
        (self.repo / ".gitignore").write_text(".env\n")
        (self.repo / ".env.example").write_text("BODS_API_KEY=\nINTERNAL_API_KEY=\n")
        (self.repo / "config.py").write_text(f'KEY = "{FAKE_KEY}"\n')
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "with key")
        (self.repo / "config.py").write_text('import os\nKEY = os.getenv("BODS_API_KEY")\n'
                                             'api_key = "AAAABBBBCCCCDDDDEEEE"\n')
        git(self.repo, "commit", "-q", "-am", "key removed")
        (self.repo / ".env").write_text(f"BODS_API_KEY={FAKE_KEY}\nINTERNAL_API_KEY=\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_key_out_of_tracked_files_but_in_history(self):
        out = validation.secrets_check(self.repo)
        self.assertFalse(out["env_tracked"])
        self.assertTrue(out["env_ignored"])
        self.assertEqual(out["example_secrets_empty"], {"BODS_API_KEY": True, "INTERNAL_API_KEY": True})
        self.assertTrue(out["bods_key_known"])
        self.assertEqual(out["files_with_key"], [])
        self.assertEqual(out["history_commits_with_key"], 2)     # added, then removed
        self.assertFalse(out["internal_api_key_set"])
        self.assertEqual([(k["file"], k["name"]) for k in out["keylike"]], [("config.py", "api_key")])
        self.assertNotIn("AAAABBBBCCCCDDDDEEEE", json.dumps(out))
        self.assertNotIn(FAKE_KEY, json.dumps(out))

    def test_key_in_a_tracked_file_is_found(self):
        (self.repo / "notes.md").write_text(f"key: {FAKE_KEY}\n")
        git(self.repo, "add", "notes.md")
        out = validation.secrets_check(self.repo)
        self.assertEqual(out["files_with_key"], ["notes.md"])


class FakeStack:
    """The parts of Compose that run() uses, with canned answers."""

    def __init__(self, pred_rows, bods_rows):
        self.pred_rows, self.bods_rows = pred_rows, bods_rows

    def ps(self):
        return [{"Service": s, "State": "running", "Health": "healthy", "Status": "Up"}
                for s in ("api", "collector", "worker")]

    def logs(self, service, since=None):
        if service == "worker":
            return f"{ts(T0 + 280, z=True)} {ts(T0 + 280, z=True)} worker t17.1: database /data/bus_data.db\n"
        if service == "collector":
            return f"{ts(T0 + 10, z=True)} x | ERROR | collector | BODS network error: boom\n"
        return ""

    def sql(self, service, db, queries):
        if service == "api":
            return {"pred": self.pred_rows}
        return {"bods": self.bods_rows, "sources": [["bods", len(self.bods_rows)]]}

    def config(self):
        return {"services": {"collector": {"environment": {"BODS_API_KEY": "s3cr3t-value-xyz",
                                                           "BODS_POLL_INTERVAL_S": "25"}},
                             "api": {"environment": {"ALERT_RISK_MEDIUM": "0.50", "INTERNAL_API_KEY": ""}}}}

    def read_text(self, service, path):
        return json.dumps({"state": "running", "models": "eta+risk", "cycle_s": 0.1, "trips": 20,
                           "latency": {"from_fetch_s": {"p50": 7.0, "p95": 8.0, "max": 9.0}}})


class RunTest(unittest.TestCase):
    def test_report_from_a_fake_stack(self):
        bods = [[ts(T0 + 25 * i, z=True)] for i in range(40)]
        stack = FakeStack(sample_rows(), bods)
        with tempfile.TemporaryDirectory() as d:
            host = Path(d) / "host.db"
            conn = sqlite3.connect(host)
            conn.execute("CREATE TABLE raw_payloads (source TEXT, fetched_at TEXT)")
            conn.executemany("INSERT INTO raw_payloads VALUES ('bods', ?)",
                             [(ts(T0 + 25 * i + 1, z=True),) for i in range(40)])
            conn.executemany("INSERT INTO raw_payloads VALUES ('tfl_disruption', ?)",
                             [(ts(T0 + 300 * i, z=True),) for i in range(3)])
            conn.commit()
            conn.close()
            import time as _time
            real_time = _time.time
            try:
                validation.time.time = lambda: T0 + 1500
                r, logs_text = validation.run(hours=1, host_db=host, probe_s=-1, repo=Path(d),
                                              stack=stack, log=lambda m: None)
            finally:
                validation.time.time = real_time
        self.assertEqual(r["latency"]["reports"], 60)
        self.assertEqual(r["latency"]["episodes"][0]["cause"]["service"], "worker")
        self.assertEqual(r["quotas"]["combined"]["pollers"], 2)
        self.assertEqual(r["quotas"]["collector_log_errors"]["bods_network"]["n"], 1)
        settings = {s["service"]: s["environment"] for s in r["settings"]}
        self.assertEqual(settings["collector"]["BODS_API_KEY"], "definida")
        self.assertEqual(settings["api"]["INTERNAL_API_KEY"], "vazia")
        md = validation.report_markdown(r)
        self.assertIn("8,0 s: cumprido", md)
        self.assertIn("arranque do worker", md)
        self.assertIn("abaixo dos 5 s que o BODS pede", md)
        self.assertNotIn("s3cr3t-value-xyz", md + json.dumps(r, default=str))
        self.assertIn("BODS network error", logs_text)


if __name__ == "__main__":
    unittest.main()
