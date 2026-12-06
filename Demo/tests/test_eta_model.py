"""Tests for the ETA model (T12).

Run from the repository root:
    python -m unittest discover -s Demo/tests -v
No network access. Uses synthetic datasets in the export format of features.py, and small
presets so each fit takes well under a second.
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

SMALL_PRESETS = {
    "tiny":  {"max_iter": 60, "learning_rate": 0.1, "max_leaf_nodes": 15, "min_samples_leaf": 20},
    "stump": {"max_iter": 30, "learning_rate": 0.1, "max_depth": 1, "min_samples_leaf": 20},
}
LINES = ("38", "73", "158")
T0 = 1796583600.0      # 2026-12-06T19:00:00Z


def synthetic(n=2000, seed=0, test_from=0.7):
    """Samples with eta_s = 1.2 · hist_travel_s (+30 s on the 73) + noise, one per second.
    split: test from the test_from share of the time span, train before (straddlers are not
    modelled here: the rows are independent)."""
    rng = np.random.default_rng(seed)
    hist = rng.uniform(30, 1500, n)
    line = rng.choice(LINES, n)
    eta = 1.2 * hist + np.where(line == "73", 30.0, 0.0) + rng.normal(0, 10, n)
    t = T0 + np.arange(n, dtype=float)
    df = pd.DataFrame({
        "t": t, "passed_at": t + eta, "eta_s": eta,
        "split": np.where(np.arange(n) >= test_from * n, "test", "train"),
        "line_ref": line, "direction": rng.choice(eta_model.DIRECTIONS, n),
        "stops_ahead": np.ceil(hist / 90).astype(int), "dist_to_stop_m": hist * 3.6,
        "progress": rng.uniform(0, 1, n), "hour": 19, "day_type": 1,
        "avg_speed_kmh": rng.uniform(5, 25, n), "segment_delay_s": np.nan,
        "headway_s": rng.uniform(200, 900, n), "headway_ratio": rng.uniform(0.5, 2, n),
        "departure_delay_s": np.nan, "hist_travel_s": hist,
        "ahead_delay_s": rng.normal(0, 30, n), "ahead_coverage": rng.uniform(0, 1, n),
        "countdown_eta_s": eta + rng.normal(-60, 30, n),
        "countdown_age_s": rng.uniform(0, 600, n),
    })
    return df


def write_dataset(df, directory):
    """Export like features.py: eta_<stamp>.csv.gz and history_<stamp>.json."""
    history = features.History(meta={"features_version": features.FEATURES_VERSION,
                                     "split_at": "2026-12-06T19:23:20+00:00", "lines": list(LINES)})
    return features.export(df, history, Path(directory))


def quiet(fn, *args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*args, **kwargs)


class ModelTest(unittest.TestCase):
    def setUp(self):
        self.df = synthetic()
        self.train = self.df[self.df["split"] == "train"]
        self.test = self.df[self.df["split"] == "test"]
        self.cats = eta_model.default_categories(self.df)

    def test_categories_are_fixed_and_sorted(self):
        self.assertEqual(self.cats, {"line_ref": ["38", "73", "158"],
                                     "direction": ["inbound", "outbound"]})

    def test_all_nan_columns_are_unused(self):
        # segment_delay_s and departure_delay_s are NaN everywhere in the synthetic data.
        model = eta_model.EtaModel("direct", SMALL_PRESETS["tiny"], self.cats).fit(self.train)
        self.assertEqual(model.unused_features, ["segment_delay_s", "departure_delay_s"])
        with_values = self.test.assign(segment_delay_s=500.0, departure_delay_s=-300.0)
        np.testing.assert_array_equal(model.predict(with_values), model.predict(self.test))

    def test_both_targets_beat_the_baseline(self):
        y = self.test["eta_s"]
        baseline = eta_model.metrics(y, self.test["hist_travel_s"])["mae"]
        for target in eta_model.TARGETS:
            model = eta_model.EtaModel(target, SMALL_PRESETS["tiny"], self.cats).fit(self.train)
            mae = eta_model.metrics(y, model.predict(self.test))["mae"]
            self.assertLess(mae, 0.5 * baseline, target)

    def test_predictions_are_never_negative(self):
        # Residual target learns −495 s; with hist_travel_s 100 s the raw sum is < 0.
        train = self.train.assign(hist_travel_s=500.0, eta_s=5.0)
        model = eta_model.EtaModel("residual", SMALL_PRESETS["stump"], self.cats).fit(train)
        pred = model.predict(self.test.assign(hist_travel_s=100.0))
        self.assertTrue((pred == 0).all())

    def test_save_and_load_give_the_same_predictions(self):
        model = eta_model.EtaModel("direct", SMALL_PRESETS["tiny"], self.cats).fit(self.train)
        with tempfile.TemporaryDirectory() as tmp:
            model_path, meta_path, meta = model.save(Path(tmp), {"role": "evaluation"})
            self.assertTrue(meta["model_version"].startswith(f"eta-{eta_model.MODEL_VERSION}-"))
            for path in (model_path, meta_path):
                back, back_meta = eta_model.EtaModel.load(path)
                np.testing.assert_array_equal(back.predict(self.test), model.predict(self.test))
                self.assertEqual(back.unused_features, ["segment_delay_s", "departure_delay_s"])
                self.assertEqual(back_meta["role"], "evaluation")
                self.assertEqual(back_meta["model_file"], model_path.name)
            # A second save in the same second does not overwrite the first.
            second, _, _ = model.save(Path(tmp), {"role": "deployment"})
            self.assertNotEqual(second, model_path)
            self.assertEqual(eta_model.latest_model(Path(tmp)).with_suffix(".joblib"), second)
            self.assertEqual(eta_model.latest_model(Path(tmp), "evaluation"), meta_path)

    def test_prepare_x_maps_categories_by_value(self):
        rows = self.test.head(6).copy()
        as_text = eta_model.prepare_X(rows, self.cats)
        rows["line_ref"] = pd.Categorical(rows["line_ref"], categories=["158", "73", "38"])
        reordered = eta_model.prepare_X(rows, self.cats)
        pd.testing.assert_frame_equal(as_text, reordered)
        self.assertEqual(list(as_text.columns), list(eta_model.FEATURES))
        # Worker rows: dicts with None for missing numbers and an unknown line.
        worker = pd.DataFrame([{**{c: None for c in eta_model.NUMERIC_FEATURES},
                                "hist_travel_s": 120, "line_ref": "999", "direction": "inbound"}])
        X = eta_model.prepare_X(worker, self.cats)
        self.assertTrue(math.isnan(X.loc[0, "headway_s"]))
        self.assertTrue(pd.isna(X.loc[0, "line_ref"]))
        model = eta_model.EtaModel("direct", SMALL_PRESETS["tiny"], self.cats).fit(self.train)
        self.assertEqual(model.predict(worker).shape, (1,))


class SplitAndMetricsTest(unittest.TestCase):
    def test_inner_split_is_chronological(self):
        rng = np.random.default_rng(1)
        t = np.sort(rng.uniform(0, 10_000, 500))
        train = pd.DataFrame({"t": t, "passed_at": t + rng.uniform(10, 1800, 500)})
        inner, val, v = eta_model.inner_split(train)
        self.assertTrue((inner["passed_at"] < v).all())
        self.assertTrue((val["t"] >= v).all())
        straddling = ((train["t"] < v) & (train["passed_at"] >= v)).sum()
        self.assertGreater(straddling, 0)
        self.assertEqual(len(inner) + len(val) + straddling, len(train))
        self.assertAlmostEqual(len(val) / len(train), eta_model.VALIDATION_FRAC, delta=0.01)

    def test_metrics_by_hand(self):
        m = eta_model.metrics([60, 200, 1000], [90, 200, 940])
        self.assertEqual(m["n"], 3)
        self.assertAlmostEqual(m["mae"], 30)
        self.assertAlmostEqual(m["rmse"], math.sqrt(1500))
        self.assertAlmostEqual(m["bias"], -10)
        self.assertAlmostEqual(m["median_ae"], 30)
        self.assertIsNone(eta_model.metrics([], [])["mae"])

    def test_baselines(self):
        df = pd.DataFrame({"hist_travel_s": [100.0, 50.0], "ahead_delay_s": [30.0, -80.0]})
        b = eta_model.baselines(df)
        np.testing.assert_array_equal(b["baseline"], [100, 50])
        np.testing.assert_array_equal(b["baseline_ahead"], [130, 0])    # clipped at 0

    def test_horizon_buckets(self):
        labels = eta_model.horizon_bucket([1, 120, 121, 1000, 1800, 1801])
        self.assertEqual(list(labels[:5]), ["0-2 min", "0-2 min", "2-5 min", "15-20 min", "20-30 min"])
        self.assertTrue(pd.isna(labels[5]))

    def test_countdown_block_uses_fresh_predictions_only(self):
        df = pd.DataFrame({"eta_s": [100.0, 200.0, 300.0, 400.0],
                           "line_ref": ["38", "38", "73", "73"],
                           "countdown_eta_s": [-20.0, 260.0, 300.0, np.nan],
                           "countdown_age_s": [10.0, 300.0, 301.0, np.nan]})
        ev = eta_model.evaluate(df, {"model": np.array([110.0, 190.0, 300.0, 400.0])})
        cd = ev["countdown"]
        self.assertEqual((cd["n"], cd["coverage"]), (2, 0.5))
        # Countdown −20 s is clipped to 0: errors 100 and 60.
        self.assertAlmostEqual(cd["overall"]["countdown"]["mae"], 80)
        self.assertAlmostEqual(cd["overall"]["model"]["mae"], 10)
        self.assertEqual(list(cd["by_line"]), ["38"])
        self.assertEqual(ev["overall"]["model"]["n"], 4)


@mock.patch.dict(eta_model.PRESETS, SMALL_PRESETS, clear=True)
class CommandLineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def dataset(self, name, **kw):
        directory = self.root / name
        data_path, _ = write_dataset(synthetic(**kw), directory)
        return data_path

    def test_evaluation_then_deployment(self):
        evaluation = self.dataset("eval")
        out = self.root / "models"
        quiet(eta_model.main, ["--dataset", str(evaluation), "--out-dir", str(out),
                               "--no-importance"])
        meta_path = eta_model.latest_model(out, "evaluation")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["role"], "evaluation")
        self.assertEqual(meta["history_file"], evaluation.name.replace("eta_", "history_")
                         .replace(".csv.gz", ".json"))
        self.assertEqual(meta["features_version"], features.FEATURES_VERSION)
        self.assertEqual(len(meta["selection"]["candidates"]), 2 * len(SMALL_PRESETS))
        self.assertEqual(meta["config_source"], "selected on validation")
        test = meta["metrics"]["test"]
        self.assertLess(test["overall"]["model"]["mae"], test["overall"]["baseline"]["mae"])
        self.assertEqual(list(test["by_line"]), list(LINES))
        self.assertGreater(test["countdown"]["n"], 0)

        all_train = self.dataset("deploy", test_from=1.0)
        quiet(eta_model.main, ["--dataset", str(all_train), "--out-dir", str(out),
                               "--from", str(meta_path)])
        deploy = json.loads(eta_model.latest_model(out).read_text(encoding="utf-8"))
        self.assertEqual(deploy["role"], "deployment")
        self.assertEqual((deploy["target"], deploy["preset"], deploy["params"]),
                         (meta["target"], meta["preset"], meta["params"]))
        self.assertNotIn("test", deploy["metrics"])
        self.assertEqual(deploy["config_source"], f"from {meta['model_version']}")

    def test_all_train_dataset_needs_a_configuration(self):
        all_train = self.dataset("deploy", test_from=1.0)
        with self.assertRaises(SystemExit):
            quiet(eta_model.main, ["--dataset", str(all_train), "--no-save"])
        quiet(eta_model.main, ["--dataset", str(all_train), "--no-save",
                               "--preset", "stump", "--target", "residual"])

    def test_report_prints_all_tables(self):
        evaluation = self.dataset("eval")
        _, meta = quiet(eta_model.train_model, evaluation, importance=True)
        text = "\n".join(eta_model.report_lines(meta))
        self.assertEqual(set(meta["metrics"]["test"]["overall"]),
                         {"baseline", "baseline_ahead", "model"})
        self.assertIn("countdown", meta["metrics"]["test"]["countdown"]["overall"])
        for needle in ("line 158", "20-30 min", "Countdown:", "validation / test", "+ahead",
                       "Permutation importance"):
            self.assertIn(needle, text)
        self.assertEqual(set(meta["importance_mae_increase_s"]), set(eta_model.FEATURES))


if __name__ == "__main__":
    unittest.main()
