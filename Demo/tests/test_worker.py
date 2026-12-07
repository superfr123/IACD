"""Tests for the live inference worker (T17).

Run from the repository root:
    python -m unittest discover -s Demo/tests -v
No network access: the API is a fake `post` function (or a patched requests.Session), the
clock is injected, and the models are tiny ones fitted on the synthetic frames of
test_eta_model.py and test_risk_model.py. The buses run on the synthetic east-west line
of test_matcher.py: outbound OA (-0.10) → OB (-0.09) → OC (-0.08).
"""
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Demo/
sys.path.insert(0, str(Path(__file__).resolve().parent))      # Demo/tests/

import collector  # noqa: E402
import eta_model  # noqa: E402
import features  # noqa: E402
import healthcheck  # noqa: E402
import requests  # noqa: E402
import risk_model  # noqa: E402
import test_eta_model as te  # noqa: E402
import test_risk_model as tr  # noqa: E402
import worker  # noqa: E402
from contract import parse_utc  # noqa: E402
from test_matcher import LAT_OUT, add_observation, insert_topology  # noqa: E402

DAY = "2026-12-07"
# The fields of Api_service/app/schemas.py PredictionIn (is_mock keeps its default).
PREDICTION_KEYS = {"observation_id", "vehicle_id", "line", "direction", "stop_id",
                   "recorded_at", "fetched_at", "eta_seconds", "delay_risk", "horizon_min",
                   "model_version", "features"}
ETA = RISK = None


def setUpModule():
    """Fit the two tiny models once; each test saves them where it needs them."""
    global ETA, RISK
    eta_df, risk_df = te.synthetic(), tr.synthetic()
    ETA = eta_model.EtaModel("direct", te.SMALL_PRESETS["tiny"],
                             eta_model.default_categories(eta_df)).fit(eta_df)
    RISK = risk_model.RiskModel(tr.SMALL_PRESETS["tiny"],
                                eta_model.default_categories(risk_df)).fit(risk_df)


def save_pair(models_dir: Path, history_name: str, eta=True, risk=True) -> None:
    """Deployment models with this history file, and the history file itself."""
    meta = {"role": "deployment", "history_file": history_name}
    if eta:
        ETA.save(models_dir, meta)
    if risk:
        RISK.save(models_dir, meta)
    (models_dir / history_name).write_text(json.dumps(features.History().to_json()),
                                           encoding="utf-8")


def at(hms: str) -> float:
    return parse_utc(f"{DAY}T{hms}+00:00").timestamp()


def add(conn, vehicle, s, lon, journey):
    """One report s seconds after 09:00:00, fetched half a second later."""
    hms = f"09:{s // 60:02d}:{s % 60:02d}"
    obs = add_observation(conn, f"{DAY}T{hms}.500Z", vehicle, f"{DAY}T{hms}+00:00",
                          lat=LAT_OUT, lon=lon)
    conn.execute("UPDATE vehicle_observations SET vehicle_journey_ref = ? WHERE id = ?",
                 (journey, obs))
    conn.commit()
    return obs


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class FakeApi:
    def __init__(self):
        self.batches, self.fail = [], None

    def __call__(self, items):
        if self.fail:
            raise worker.PostError(self.fail)
        self.batches.append(items)
        return {"stored": len(items), "alerts": 1, "high": 0, "medium": 1}


class WorkerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.conn = collector.open_db(self.root / "bus.db")
        insert_topology(self.conn)
        # V1 ran the whole route 09:00:00–09:04:00 (its last report is past OC);
        # V2 left at 09:04:00 and at 09:05:30 is between OA and OB.
        for i in range(9):
            add(self.conn, "V1", i * 30, -0.0990 + 0.0025 * i, "J1")
        for i in range(4):
            self.v2_last = add(self.conn, "V2", 240 + i * 30, -0.0990 + 0.0025 * i, "J2")
        self.models = self.root / "models"
        self.status = self.root / "worker_status.json"
        self.clock = Clock(at("09:05:40"))
        self.api = FakeApi()
        self.logs = []
        self.workers = []

    def tearDown(self):
        for w in self.workers:
            w.close()                 # Windows cannot delete an open database file
        self.conn.close()
        self.tmp.cleanup()

    def worker(self, post="api", db="bus.db"):
        w = worker.Worker(self.root / db, self.models, self.root / "datasets",
                          self.status, self.api if post == "api" else post,
                          clock=self.clock, log=self.logs.append)
        self.workers.append(w)
        return w

    def health(self):
        now = datetime.fromtimestamp(self.clock.t, timezone.utc)
        return healthcheck.check_worker(self.status, now)

    def test_one_cycle_posts_the_stops_ahead_of_each_fresh_bus(self):
        save_pair(self.models, "history_A.json")
        status = self.worker().step()
        self.assertEqual(status["state"], "running")
        self.assertEqual(len(self.api.batches), 1)
        items = self.api.batches[0]
        # Only V2: V1's last report is past the last stop.
        self.assertEqual([(i["vehicle_id"], i["stop_id"]) for i in items], [("V2", "OB"), ("V2", "OC")])
        for it in items:
            self.assertEqual(set(it), PREDICTION_KEYS)
            self.assertEqual(it["observation_id"], str(self.v2_last))
            self.assertEqual((it["line"], it["direction"], it["horizon_min"]), ("38", "outbound", 15))
            self.assertEqual(it["recorded_at"], f"{DAY}T09:05:30+00:00")
            self.assertEqual(it["fetched_at"], f"{DAY}T09:05:30.500Z")
            self.assertGreaterEqual(it["eta_seconds"], 0)
            self.assertTrue(0 <= it["delay_risk"] <= 1)
            self.assertRegex(it["model_version"], r"^eta-t12\.1-\S+\+risk-t13\.1-\S+$")
            self.assertEqual(set(it["features"]), set(worker.EXPLAIN_FEATURES))
            self.assertIsNone(it["features"]["segment_delay_s"])   # NaN: no segment done yet
        self.assertEqual(items[0]["delay_risk"], items[1]["delay_risk"])   # one risk per report
        json.dumps(items, allow_nan=False)                                  # valid JSON
        self.assertEqual(status["latency"]["from_fetch_s"]["p95"], 9.5)
        self.assertEqual(self.health()[0], True)

    def test_a_report_is_sent_once_and_the_next_one_is_sent(self):
        save_pair(self.models, "history_A.json")
        w = self.worker()
        w.step()
        self.clock.t += 10
        w.step()                                    # nothing new: no post
        self.assertEqual(len(self.api.batches), 1)
        self.assertEqual(w.status["predictions"], 0)
        new = add(self.conn, "V2", 360, -0.0890, "J2")   # just past OB
        self.clock.t = at("09:06:05")
        w.step()
        self.assertEqual([(i["observation_id"], i["stop_id"]) for i in self.api.batches[1]],
                         [(str(new), "OC")])

    def test_stale_reports_are_not_predicted(self):
        save_pair(self.models, "history_A.json")
        self.clock.t = at("09:05:30") + worker.MAX_REPORT_AGE_S + 1
        status = self.worker().step()
        self.assertEqual(self.api.batches, [])
        self.assertEqual(status["stale_reports"], 2)
        self.assertEqual(self.health()[0], True)    # quiet, not broken

    def test_only_the_newest_trip_of_a_bus_is_predicted(self):
        save_pair(self.models, "history_A.json")
        # V1 starts another outbound trip right away: its old trip's last report is fresh too.
        add(self.conn, "V1", 280, -0.0990, "J3")
        add(self.conn, "V1", 310, -0.0965, "J3")
        self.worker().step()
        self.assertEqual(sorted({(i["vehicle_id"], i["observation_id"]) for i in self.api.batches[0]}),
                         sorted({("V2", str(self.v2_last)),
                                 ("V1", str(self.conn.execute("SELECT MAX(id) FROM vehicle_observations WHERE vehicle_ref='V1'").fetchone()[0]))}))

    def test_waits_for_a_complete_pair_of_models(self):
        w = self.worker()
        self.assertEqual(w.step()["state"], "waiting_for_models")
        self.assertFalse(self.health()[0])
        save_pair(self.models, "history_A.json", risk=False)
        save_pair(self.models, "history_B.json", eta=False)      # other history: no pair
        self.clock.t += worker.MODEL_CHECK_S
        self.assertEqual(w.step()["state"], "waiting_for_models")
        save_pair(self.models, "history_A.json", eta=False)
        self.clock.t += worker.MODEL_CHECK_S
        status = w.step()
        self.assertEqual(status["state"], "running")
        self.assertEqual(w.models.key[2], "history_A.json")
        self.assertEqual(len(self.api.batches), 1)    # V2's report, 130 s old, still fresh

    def test_newer_models_are_swapped_in_and_bad_ones_ignored(self):
        save_pair(self.models, "history_A.json")
        w = self.worker()
        w.step()
        first = w.models.version
        time.sleep(1.1)                           # artifacts are stamped to the second
        save_pair(self.models, "history_B.json")
        w.step()                                  # checked at most every MODEL_CHECK_S
        self.assertEqual(w.models.version, first)
        self.clock.t += worker.MODEL_CHECK_S
        w.step()
        self.assertNotEqual(w.models.version, first)
        self.assertEqual(w.models.key[2], "history_B.json")
        second = w.models.version

        # A newer pair whose .joblib is broken: logged once, the current models stay.
        time.sleep(1.1)
        save_pair(self.models, "history_C.json")
        newest = sorted(self.models.glob("eta_*.joblib"))[-1]
        newest.write_bytes(b"not a model")
        for _ in range(2):
            self.clock.t += worker.MODEL_CHECK_S
            w.step()
        self.assertEqual(w.models.version, second)
        self.assertEqual(sum("could not load" in line for line in self.logs), 1)

    def test_a_failed_post_is_reported_and_the_loop_goes_on(self):
        save_pair(self.models, "history_A.json")
        w = self.worker()
        self.api.fail = "HTTP 503: down"
        status = w.step()
        self.assertEqual((status["state"], status["post_ok"]), ("api_error", False))
        self.assertEqual(self.health(), (False, "worker: last post failed: HTTP 503: down"))
        self.api.fail = None
        add(self.conn, "V2", 360, -0.0890, "J2")
        self.clock.t = at("09:06:05")
        status = w.step()
        self.assertEqual((status["state"], status["post_ok"]), ("running", True))
        self.assertEqual(status["last_error"], "HTTP 503: down")   # kept for inspection
        self.assertTrue(self.health()[0])

    def test_a_missing_database_does_not_stop_the_worker(self):
        save_pair(self.models, "history_A.json")
        w = self.worker(db="none.db")
        self.assertEqual(w.step()["state"], "db_error")
        self.assertFalse(self.health()[0])

    def test_dry_run_prints_instead_of_posting(self):
        save_pair(self.models, "history_A.json")
        status = self.worker(post=None).step()
        self.assertEqual(status["predictions"], 2)
        self.assertIsNone(status["post_ok"])
        self.assertTrue(any("V2" in line and "2 stops" in line for line in self.logs))

    def test_run_stops_cleanly_on_ctrl_c(self):
        save_pair(self.models, "history_A.json")
        w = self.worker()

        def interrupt(_):
            raise KeyboardInterrupt
        w.run(interval=10, sleep=interrupt)
        self.assertEqual(json.loads(self.status.read_text(encoding="utf-8"))["state"], "stopped")
        self.assertIsNone(w.conn)


class PosterTest(unittest.TestCase):
    def response(self, status=201, body=None):
        r = mock.Mock(status_code=status, text="detail")
        r.json.return_value = body or {"stored": 2, "alerts": 1, "high": 1, "medium": 0}
        return r

    def test_chunks_and_key(self):
        with mock.patch.object(requests.Session, "post", return_value=self.response()) as post, \
                mock.patch.object(worker, "BATCH_MAX", 2):
            answer = worker.make_poster("http://api:8000/", "secret")([{"a": i} for i in range(5)])
        self.assertEqual(post.call_count, 3)
        url = post.call_args.args[0]
        self.assertEqual(url, "http://api:8000/predictions/batch")
        self.assertEqual(post.call_args.kwargs["headers"], {"X-API-Key": "secret"})
        self.assertEqual(answer["high"], 3)

    def test_errors_become_post_errors(self):
        with mock.patch.object(requests.Session, "post", return_value=self.response(401)):
            with self.assertRaisesRegex(worker.PostError, "HTTP 401"):
                worker.make_poster("http://api:8000")([{}])
        with mock.patch.object(requests.Session, "post",
                               side_effect=requests.ConnectionError("refused")):
            with self.assertRaisesRegex(worker.PostError, "ConnectionError"):
                worker.make_poster("http://api:8000")([{}])


class LatencyTest(unittest.TestCase):
    def test_per_report_not_per_stop(self):
        items = [{"observation_id": "1", "recorded_at": f"{DAY}T09:00:00+00:00",
                  "fetched_at": f"{DAY}T09:00:20.000Z"}] * 5 + \
                [{"observation_id": "2", "recorded_at": f"{DAY}T09:00:00+00:00",
                  "fetched_at": f"{DAY}T09:00:10.000Z"}]
        lat = worker.latency(items, at("09:00:30"))
        self.assertEqual(lat["from_fetch_s"], {"p50": 15.0, "p95": 19.5, "max": 20.0})
        self.assertEqual(lat["from_gps_s"]["max"], 30.0)


if __name__ == "__main__":
    unittest.main()
