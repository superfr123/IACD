"""Tests for the delay-risk model (T13).

Run from the repository root:
    python -m unittest discover -s Demo/tests -v
No network access. Synthetic risk datasets where the event is more likely at low speed,
and small presets so each fit takes well under a second.
"""
import contextlib
import io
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

import eta_model  # noqa: E402
import features  # noqa: E402
import risk_model  # noqa: E402

SMALL_PRESETS = {
    "tiny":  {"max_iter": 60, "learning_rate": 0.1, "max_leaf_nodes": 15, "min_samples_leaf": 20},
    "stump": {"max_iter": 30, "learning_rate": 0.1, "max_depth": 1, "min_samples_leaf": 20},
}
LINES = ("38", "73", "158")
T0 = 1796583600.0      # 2026-12-06T19:00:00Z


def synthetic(n=3000, seed=0, test_from=0.7):
    """One report every 10 s; P(event) falls with avg_speed_kmh. departure_delay_s is NaN
    everywhere (an unused feature)."""
    rng = np.random.default_rng(seed)
    speed = rng.uniform(2, 30, n)
    event = rng.random(n) < 1 / (1 + np.exp(-(2.0 - 0.25 * speed)))
    t = T0 + 10.0 * np.arange(n)
    return pd.DataFrame({
        "t": t, "window_end": t + 900, "window_s": 900.0,
        "split": np.where(np.arange(n) >= test_from * n, "test", "train"),
        "future_delay_s": np.where(event, 200.0, -50.0), "delay_event": event.astype(int),
        "line_ref": rng.choice(LINES, n), "direction": rng.choice(eta_model.DIRECTIONS, n),
        "progress": rng.uniform(0, 1, n), "hour": 19, "day_type": 1, "avg_speed_kmh": speed,
        "segment_delay_s": rng.normal(0, 60, n), "headway_s": rng.uniform(200, 900, n),
        "headway_ratio": rng.uniform(0.5, 2, n), "departure_delay_s": np.nan,
        "window_median_s": 900.0, "window_stops": rng.integers(3, 12, n),
        "ahead_delay_window_s": rng.normal(0, 30, n), "ahead_coverage_window": rng.uniform(0, 1, n),
    })


def write_dataset(df, directory, stamp="20261207T1000Z"):
    """risk_<stamp>.csv.gz and history_<stamp>.json, in the format of features.export."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    out = df.copy()
    for c in ("t", "window_end"):
        out[c] = pd.to_datetime(out[c], unit="s", utc=True).dt.strftime("%Y-%m-%dT%H:%M:%S+00:00")
    path = directory / f"risk_{stamp}.csv.gz"
    out.to_csv(path, index=False, compression="gzip")
    history = features.History(meta={"risk_version": features.RISK_VERSION,
                                      "features_version": features.FEATURES_VERSION})
    (directory / f"history_{stamp}.json").write_text(json.dumps(history.to_json()), encoding="utf-8")
    return path


def quiet(fn, *args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*args, **kwargs)


class ModelTest(unittest.TestCase):
    def setUp(self):
        self.df = synthetic()
        self.train = self.df[self.df["split"] == "train"]
        self.test = self.df[self.df["split"] == "test"]
        self.cats = eta_model.default_categories(self.df)
        self.inner, self.val, _ = eta_model.inner_split(self.train, end_col="window_end")

    def model(self):
        return risk_model.RiskModel(SMALL_PRESETS["tiny"], self.cats).fit(self.inner).calibrate(self.val)

    def test_calibrated_probabilities(self):
        model = self.model()
        raw, p = model.raw_proba(self.test), model.predict_proba(self.test)
        self.assertTrue(((p >= 0) & (p <= 1)).all())
        order = np.argsort(raw, kind="stable")
        self.assertTrue((np.diff(p[order]) >= -1e-12).all())     # isotonic: same ranking
        m = risk_model.classification_metrics(self.test["delay_event"], p)
        self.assertGreater(m["roc_auc"], 0.75)
        self.assertEqual(model.unused_features, ["departure_delay_s"])

    def test_one_class_cannot_be_fitted(self):
        with self.assertRaises(SystemExit):
            risk_model.RiskModel(SMALL_PRESETS["tiny"], self.cats).fit(self.inner.assign(delay_event=0))

    def test_save_and_load_give_the_same_probabilities(self):
        model = self.model()
        with tempfile.TemporaryDirectory() as tmp:
            model_path, meta_path, meta = model.save(Path(tmp), {"role": "evaluation"})
            self.assertTrue(meta["model_version"].startswith(f"risk-{risk_model.MODEL_VERSION}-"))
            back, back_meta = risk_model.RiskModel.load(meta_path)
            np.testing.assert_array_equal(back.predict_proba(self.test), model.predict_proba(self.test))
            self.assertEqual(back_meta["role"], "evaluation")
            self.assertEqual(eta_model.latest_model(Path(tmp), "evaluation", prefix="risk"), meta_path)
            self.assertIsNone(eta_model.latest_model(Path(tmp), "evaluation"))    # no eta_ files

    def test_selection_prefers_the_model_that_ranks(self):
        with mock.patch.dict(risk_model.PRESETS, SMALL_PRESETS, clear=True):
            model, preset, candidates = quiet(risk_model.select_preset, self.inner, self.val, self.cats)
        self.assertEqual(len(candidates), 2)
        best = max(candidates, key=lambda c: c["val_roc_auc"])
        self.assertEqual(preset, best["preset"])
        self.assertIsNone(model.calibrator)


class MetricsTest(unittest.TestCase):
    def test_flag_metrics_by_hand(self):
        m = risk_model.flag_metrics([1, 1, 0, 0, 0], [1, 0, 1, 0, 0])
        self.assertAlmostEqual(m["flagged"], 0.4)
        self.assertAlmostEqual(m["precision"], 0.5)
        self.assertAlmostEqual(m["recall"], 0.5)
        self.assertAlmostEqual(m["fpr"], 1 / 3)
        self.assertAlmostEqual(m["f1"], 0.5)
        none = risk_model.flag_metrics([1, 0], [0, 0])
        self.assertIsNone(none["precision"])
        self.assertIsNone(none["f1"])

    def test_best_threshold_separates(self):
        thr = risk_model.best_threshold([0, 0, 1, 1], [0.1, 0.2, 0.8, 0.9])
        self.assertTrue(0.2 < thr <= 0.8)
        self.assertIsNone(risk_model.best_threshold([0, 0], [0.1, 0.2]))

    def test_reliability_bins(self):
        r = risk_model.reliability([0, 1, 1], [0.05, 0.15, 0.95])
        self.assertEqual([b["bin"] for b in r], ["0.0-0.1", "0.1-0.2", "0.9-1.0"])
        self.assertEqual([b["observed"] for b in r], [0, 1, 1])

    def test_api_rule(self):
        df = pd.DataFrame({"avg_speed_kmh": [5, 20, 20, 20, np.nan],
                           "segment_delay_s": [0, 70, 0, 0, np.nan],
                           "headway_ratio": [1, 1, 2, 1, np.nan]})
        self.assertEqual(list(risk_model.api_rule(df)), [True, True, True, False, False])

    def test_classification_metrics_with_one_class(self):
        m = risk_model.classification_metrics([0, 0, 0], [0.1, 0.2, 0.3])
        self.assertIsNone(m["roc_auc"])
        self.assertIsNone(m["avg_precision"])
        self.assertAlmostEqual(m["rate"], 0)
        self.assertTrue(math.isfinite(m["log_loss"]))


@mock.patch.dict(risk_model.PRESETS, SMALL_PRESETS, clear=True)
class CommandLineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_evaluation_then_deployment(self):
        evaluation = write_dataset(synthetic(), self.root / "eval")
        out = self.root / "models"
        quiet(risk_model.main, ["--dataset", str(evaluation), "--out-dir", str(out), "--no-importance"])
        meta_path = eta_model.latest_model(out, "evaluation", prefix="risk")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual((meta["role"], meta["config_source"]), ("evaluation", "selected on validation"))
        self.assertEqual(meta["history_file"], "history_20261207T1000Z.json")
        self.assertEqual(len(meta["selection"]), len(SMALL_PRESETS))
        test = meta["metrics"]["test"]
        self.assertGreater(test["overall"]["roc_auc"], 0.75)
        self.assertEqual(list(test["by_line"]), list(LINES))
        self.assertIn("0.50", test["thresholds"])
        self.assertIsNotNone(meta["recommended_thresholds"]["medium"])
        self.assertGreaterEqual(meta["recommended_thresholds"]["high"],
                                meta["recommended_thresholds"]["medium"])

        all_train = write_dataset(synthetic(test_from=1.0), self.root / "deploy")
        quiet(risk_model.main, ["--dataset", str(all_train), "--out-dir", str(out),
                                "--from", str(meta_path)])
        deploy = json.loads(eta_model.latest_model(out, prefix="risk").read_text(encoding="utf-8"))
        self.assertEqual(deploy["role"], "deployment")
        self.assertEqual((deploy["preset"], deploy["params"]), (meta["preset"], meta["params"]))
        self.assertNotIn("test", deploy["metrics"])

    def test_all_train_dataset_needs_a_configuration(self):
        all_train = write_dataset(synthetic(test_from=1.0), self.root / "deploy")
        with self.assertRaises(SystemExit):
            quiet(risk_model.main, ["--dataset", str(all_train), "--no-save"])
        quiet(risk_model.main, ["--dataset", str(all_train), "--no-save", "--preset", "stump"])

    def test_report_prints_all_parts(self):
        evaluation = write_dataset(synthetic(), self.root / "eval")
        _, meta = quiet(risk_model.train_model, evaluation, importance=True)
        text = "\n".join(risk_model.report_lines(meta))
        for needle in ("line 158", "Reliability", "API reason rule", "recommended medium",
                       "ALERT_RISK_HIGH", "Permutation importance"):
            self.assertIn(needle, text)
        self.assertEqual(set(meta["importance_log_loss_increase"]), set(risk_model.FEATURES))


if __name__ == "__main__":
    unittest.main()
