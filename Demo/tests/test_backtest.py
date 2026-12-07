"""Tests for the backtest (T18).

Run from the repository root:
    python -m unittest discover -s Demo/tests -v
No network access. Hand-built report sequences for the alert replay and the episode
matching; synthetic datasets of test_eta_model.py and test_risk_model.py, with small
presets, for a whole run.
"""
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Demo/
sys.path.insert(0, str(Path(__file__).resolve().parent))      # Demo/tests/

import backtest  # noqa: E402
import collector  # noqa: E402
import eta_model  # noqa: E402
import risk_model  # noqa: E402
import test_eta_model  # noqa: E402
import test_risk_model  # noqa: E402
from test_matcher import add_observation  # noqa: E402

KW = {"clear_margin": 0.05, "expire_s": 300.0, "staleness_s": 300.0}


def reports(rows):
    """Servable reports from (vehicle, t, score[, servable]); seen 20 s after t."""
    df = pd.DataFrame({"vehicle_ref": [r[0] for r in rows], "line_ref": "38",
                       "t": [float(r[1]) for r in rows],
                       "servable": [r[3] if len(r) > 3 else True for r in rows]})
    df["seen_at"] = df["t"] + 20
    return df, np.array([r[2] for r in rows], dtype=float)


class ReplayTest(unittest.TestCase):
    def test_open_update_band_and_close(self):
        # Opens at 0.6, high at 0.8, then 8 reports (400 s) in the band 0.45–0.50: kept and
        # refreshed, so no expiry; closes below 0.45.
        scores = [0.1, 0.6, 0.8] + [0.47] * 8 + [0.3, 0.1]
        df, s = reports([("V1", 50 * i, x) for i, x in enumerate(scores)])
        alerts, state = backtest.replay(df, s, 0.5, 0.75, **KW)
        self.assertEqual(len(alerts), 1)
        a = alerts[0]
        self.assertEqual((a["start"], a["end"], a["status"], a["level"]), (70.0, 570.0, "closed", "high"))
        self.assertEqual(a["reports"], 10)
        self.assertEqual(state.tolist(), [False] + [True] * 10 + [False, False])

    def test_expiry_after_a_gap_and_a_new_alert(self):
        # The worker re-posts the report at t = 0 until 300 s; the alert expires 300 s later.
        df, s = reports([("V2", 0, 0.6), ("V2", 1000, 0.6)])
        alerts, state = backtest.replay(df, s, 0.5, 0.75, **KW)
        self.assertEqual([(a["start"], a["end"], a["status"]) for a in alerts],
                         [(20.0, 600.0, "expired"), (1020.0, 1600.0, "expired")])
        self.assertTrue(state.all())

    def test_buses_are_independent_and_unserved_reports_ignored(self):
        df, s = reports([("V1", 0, 0.9, False), ("V1", 50, 0.2), ("V2", 0, 0.6), ("V2", 50, 0.1)])
        alerts, state = backtest.replay(df, s, 0.5, 0.75, **KW)
        self.assertEqual([(a["vehicle_ref"], a["status"], a["end"]) for a in alerts],
                         [("V2", "closed", 70.0)])
        self.assertEqual(state.tolist(), [False, False, True, False])


def alert(vehicle, start, end, line="38"):
    return {"vehicle_ref": vehicle, "line_ref": line, "start": start, "end": end,
            "level": "medium", "reports": 1}


def episode(vehicle, onset, end, line="38"):
    return {"vehicle_ref": vehicle, "line_ref": line, "start": onset, "end": end, "onset": onset,
            "onset_known": True, "trip_key": f"{vehicle}|{onset}"}


class MatchTest(unittest.TestCase):
    def test_early_late_missed_and_false(self):
        alerts = [alert("V1", 500, 1200), alert("V1", 3000, 6000),   # early 500 s; early, capped
                  alert("V2", 2200, 2600),                           # late by 200 s
                  alert("V3", 1000, 3000)]                           # ends before onset − 15 min
        episodes = [episode("V1", 1000, 1100), episode("V1", 5000, 5100),
                    episode("V2", 2000, 2500), episode("V3", 4000, 4200)]
        m = backtest.match(alerts, episodes, {"hours": 2.0, "reports": 100})
        self.assertEqual((m["alerts"], m["confirmed"], m["episodes"]), (4, 3, 4))
        self.assertEqual((m["detected"], m["early"], m["late"]), (3, 2, 1))
        self.assertAlmostEqual(m["precision"], 0.75)
        self.assertAlmostEqual(m["recall"], 0.75)
        self.assertAlmostEqual(m["recall_early"], 0.5)
        self.assertEqual(m["lead_s"]["median"], 500)          # leads 500, 900 (capped), −200
        self.assertAlmostEqual(m["lead_s"]["ge_300"], 2 / 3)
        self.assertAlmostEqual(m["false_per_bus_hour"], 0.5)
        self.assertAlmostEqual(m["reports_under_alert"], 0.04)

    def test_nothing_to_match(self):
        m = backtest.match([], [episode("V1", 100, 200)], {"hours": 1.0, "reports": 10})
        self.assertEqual((m["recall"], m["precision"], m["lead_s"]), (0.0, None, None))


class EpisodesTest(unittest.TestCase):
    def frame(self, with_onset=True):
        df = pd.DataFrame({"trip_key": ["A"] * 6 + ["B"] * 2, "vehicle_ref": "V1", "line_ref": "38",
                           "t": [0, 50, 100, 150, 200, 900, 0, 50],
                           "delay_event": [0, 1, 1, 0, 1, 1, 1, 1],
                           "delay_onset_s": [np.nan, 300, 250, np.nan, 100, 80, 40, 30]})
        return df if with_onset else df.drop(columns="delay_onset_s")

    def test_runs_of_events_split_by_gaps_and_trips(self):
        eps = backtest.delay_episodes(self.frame())
        self.assertEqual([(e["trip_key"], e["start"], e["end"], e["onset"]) for e in eps],
                         [("A", 50, 100, 350), ("A", 200, 200, 300), ("A", 900, 900, 980),
                          ("B", 0, 50, 40)])
        self.assertTrue(all(e["onset_known"] for e in eps))

    def test_without_the_onset_column_the_onset_is_the_first_report(self):
        eps = backtest.delay_episodes(self.frame(with_onset=False))
        self.assertEqual([e["onset"] for e in eps], [50, 200, 900, 0])
        self.assertFalse(any(e["onset_known"] for e in eps))


class BootstrapTest(unittest.TestCase):
    def test_interval_by_trip(self):
        rng = np.random.default_rng(1)
        groups = np.repeat([f"T{i}" for i in range(40)], 25)
        a, b = rng.normal(0, 100, 1000), rng.normal(0, 120, 1000)
        r = backtest.bootstrap_diff(groups, a, b, 500, seed=3)
        self.assertEqual((r["n"], r["trips"]), (1000, 40))
        self.assertAlmostEqual(r["diff"], np.abs(a).mean() - np.abs(b).mean())
        self.assertLess(r["lo"], r["diff"])
        self.assertLess(r["diff"], r["hi"])
        self.assertEqual(backtest.bootstrap_diff(groups, a, b, 500, seed=3), r)   # reproducible
        none = backtest.bootstrap_diff(groups, a, b, 0, seed=3)
        self.assertEqual((none["lo"], none["hi"]), (None, None))
        same = backtest.bootstrap_diff(groups, a, a, 200, seed=0)
        self.assertEqual((same["diff"], same["lo"], same["hi"]), (0.0, 0.0, 0.0))

    def test_empty(self):
        r = backtest.bootstrap_diff(np.array([], dtype=object), np.array([]), np.array([]), 100, 0)
        self.assertEqual((r["n"], r["diff"]), (0, None))


class FirstFetchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "bus.db"
        conn = collector.open_db(self.db)
        # V1 at 10:00:00 first fetched 30 s later, then repeated; V2 at 10:00:00 first fetched
        # 400 s later (too late for the worker).
        add_observation(conn, "2026-12-07T10:00:30.000Z", "V1", "2026-12-07T10:00:00+00:00")
        add_observation(conn, "2026-12-07T10:01:30.000Z", "V1", "2026-12-07T10:00:00+00:00")
        add_observation(conn, "2026-12-07T10:06:40.000Z", "V2", "2026-12-07T10:00:00+00:00")
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_first_fetch_and_servable(self):
        t = pd.Timestamp("2026-12-07T10:00:00Z").timestamp()
        seen = backtest.first_seen(self.db, ["38"], t - 3600)
        self.assertEqual(len(seen), 2)
        df = pd.DataFrame({"vehicle_ref": ["V1", "V2", "V3"], "t": [t, t, t]})
        missing = backtest.attach_seen(df, seen, 300)
        self.assertEqual(missing, 1)
        self.assertEqual((df["seen_at"] - df["t"]).tolist()[:2], [30.0, 400.0])
        self.assertTrue(math.isnan(df["seen_at"][2]))
        self.assertEqual(df["servable"].tolist(), [True, False, False])

    def test_without_a_database_every_report_is_servable(self):
        df = pd.DataFrame({"vehicle_ref": ["V1"], "t": [100.0]})
        self.assertEqual(backtest.attach_seen(df, None, 300), 0)
        self.assertEqual((df["seen_at"][0], bool(df["servable"][0])), (100.0, True))


def eta_dataset():
    df = test_eta_model.synthetic()
    i = np.arange(len(df))
    return df.assign(trip_key=[f"T{k}" for k in i // 50], vehicle_ref=[f"V{k % 5}" for k in i // 50],
                     atco_code="490000001A")


def risk_dataset():
    df = test_risk_model.synthetic()
    i = np.arange(len(df))
    return df.assign(trip_key=[f"T{k}" for k in i // 30], vehicle_ref=[f"V{k % 4}" for k in i // 30],
                     delay_onset_s=np.where(df["delay_event"] == 1, 300.0, np.nan))


@mock.patch.dict(eta_model.PRESETS, test_eta_model.SMALL_PRESETS, clear=True)
@mock.patch.dict(risk_model.PRESETS, test_risk_model.SMALL_PRESETS, clear=True)
class RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.datasets, self.models, self.out = root / "datasets", root / "models", root / "reports"
        eta_path, _ = test_eta_model.write_dataset(eta_dataset(), self.datasets)
        risk_path = test_risk_model.write_dataset(risk_dataset(), self.datasets)
        for module, path in ((eta_model, eta_path), (risk_model, risk_path)):
            model, meta = test_eta_model.quiet(module.train_model, path, importance=False)
            model.save(self.models, meta)

    def tearDown(self):
        self.tmp.cleanup()

    def run_backtest(self, **kw):
        return test_eta_model.quiet(
            backtest.run, backtest.resolve_model(None, self.models, "eta"),
            backtest.resolve_model(None, self.models, "risk"), self.datasets, None,
            n_boot=50, **kw)

    def test_scores_the_saved_models_without_refitting(self):
        r = self.run_backtest()
        self.assertFalse([w for w in r["warnings"] if "recalculad" in w], r["warnings"])
        e, k = r["eta"], r["risk"]
        self.assertEqual(e["coverage"]["overall"]["model"], 1.0)        # no database: all served
        fresh = e["coverage"]["overall"]["countdown"]
        self.assertGreater(fresh, 0.3)
        self.assertLess(fresh, 0.7)                                     # ages up to 600 s
        self.assertEqual(e["common"]["overall"]["model"]["n"], e["own"]["countdown"]["overall"]["countdown"]["n"])
        boot = e["bootstrap"]["model_vs_countdown"]["overall"]
        self.assertLessEqual(boot["lo"], boot["diff"])
        self.assertLessEqual(boot["diff"], boot["hi"])
        self.assertEqual(set(k["alerts"]), {"model_api", "model_recommended", "api_rule", "always"})
        always = k["alerts"]["always"]["overall"]
        self.assertEqual((always["recall"], always["report_state"]["fpr"]), (1.0, 1.0))
        self.assertEqual(k["episodes_without_onset"], 0)
        self.assertEqual(len(k["sweep"]), len(backtest.SWEEP))

    def test_command_line_writes_both_reports(self):
        test_eta_model.quiet(backtest.main, ["--models-dir", str(self.models), "--datasets-dir",
                                             str(self.datasets), "--no-db", "--bootstrap", "20",
                                             "--out-dir", str(self.out)])
        [md] = self.out.glob("backtest_*.md")
        [js] = self.out.glob("backtest_*.json")
        text = md.read_text(encoding="utf-8")
        for heading in ("## 1. ETA", "### 1.4 Incerteza", "### 2.2 Episódios e alertas", "## 3. Limitações"):
            self.assertIn(heading, text)
        result = json.loads(js.read_text(encoding="utf-8"))
        self.assertEqual(result["backtest_version"], backtest.BACKTEST_VERSION)
        self.assertIsNone(result["inputs"]["database"])

    def test_deployment_models_are_refused(self):
        with self.assertRaises(SystemExit):
            backtest.load_test({"role": "deployment", "dataset_file": "x"}, self.datasets,
                               eta_model.load_dataset, backtest.ETA_EXTRA)
        with self.assertRaises(SystemExit):
            backtest.resolve_model(None, Path(self.tmp.name) / "empty", "eta")


if __name__ == "__main__":
    unittest.main()
