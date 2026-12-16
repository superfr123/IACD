"""Tests for the drift report (T22).

Run from the repository root:
    python -m unittest discover -s Demo/tests -v
No network access. The synthetic datasets of the backtest tests, spread over three service
days (the last one is the test split, and slower), and the small presets of the model tests.
"""
import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Demo/

import drift  # noqa: E402
import eta_model  # noqa: E402
import features  # noqa: E402
import risk_model  # noqa: E402
import test_backtest  # noqa: E402
import test_eta_model  # noqa: E402
import test_risk_model  # noqa: E402

DAY = 86400.0
D0 = 1796616000.0      # 2026-12-07T04:00:00Z: start of service day 2026-12-07 (London = UTC in December)


class PsiTest(unittest.TestCase):
    def setUp(self):
        self.rng = np.random.default_rng(0)

    def test_same_distribution_is_stable(self):
        x = self.rng.normal(0, 1, 5000)
        self.assertAlmostEqual(drift.psi(x, x), 0.0)
        self.assertLess(drift.psi(x, self.rng.normal(0, 1, 3000)), 0.10)
        self.assertEqual(drift.psi_level(0.05), "estável")

    def test_shifted_distribution_is_significant(self):
        v = drift.psi(self.rng.normal(0, 1, 5000), self.rng.normal(1, 1, 5000))
        self.assertGreater(v, 0.25)
        self.assertEqual(drift.psi_level(v), "significativa")
        self.assertEqual(drift.psi_level(0.15), "moderada")

    def test_missing_values_and_values_out_of_range_count(self):
        x = self.rng.normal(0, 1, 5000)
        y = x.copy()
        y[:1500] = np.nan
        self.assertGreater(drift.psi(x, y), 0.25)                     # 30% now missing
        self.assertGreater(drift.psi(np.ones(100), np.full(100, 2.0)), 0.25)   # above the training max
        self.assertGreater(drift.psi(np.full(100, np.nan), np.ones(100)), 0.25)
        self.assertIsNone(drift.psi([], x))

    def test_tied_values_keep_their_own_bin(self):
        # binary feature: 7% ones in training, 74% in the test (day_type, 14 Dec run)
        train = np.r_[np.zeros(930), np.ones(70)]
        test = np.r_[np.zeros(260), np.ones(740)]
        self.assertGreater(drift.psi(train, test), 0.25)
        self.assertAlmostEqual(drift.psi(train, train), 0.0)
        # a mass at zero that grows (ahead_delay_s) must show up too
        rest = self.rng.normal(60, 30, 600)
        self.assertGreater(drift.psi(np.r_[np.zeros(400), rest], np.r_[np.zeros(800), rest[:200]]), 0.25)

    def test_categories(self):
        a = ["38"] * 50 + ["73"] * 50
        self.assertAlmostEqual(drift.psi_categories(a, a), 0.0)
        self.assertGreater(drift.psi_categories(a, ["38"] * 50 + ["158"] * 50), 0.25)
        self.assertGreater(drift.psi_categories(a, ["38"] * 50 + [None] * 50), 0.25)

    def test_service_days_match_features(self):
        t = np.array([D0 - 1, D0, D0 + DAY - 1, D0 + DAY])
        self.assertEqual([int(d) for d in drift.service_days(t)],
                         [features.service_day(x) for x in t])
        self.assertEqual(len(set(drift.service_days(t))), 3)

    def test_a_day_cut_by_the_split_gives_two_groups(self):
        t = D0 + np.array([-60.0, 60.0, 7200.0, DAY + 60.0])
        df = pd.DataFrame({"t": t, "split": ["train", "train", "test", "test"]})
        groups = [(date.fromordinal(d).isoformat(), s, list(np.flatnonzero(m)))
                  for (d, s), m in drift._groups(df)]
        self.assertEqual(groups, [("2026-12-06", "train", [0]), ("2026-12-07", "train", [1]),
                                  ("2026-12-07", "test", [2]), ("2026-12-08", "test", [3])])


def spread(df, n_days=3):
    """The samples spread evenly over n_days service days from D0 + 1 h; test = the last day."""
    out = df.copy()
    t = D0 + 3600.0 + np.arange(len(out)) * ((n_days * DAY - 7200.0) / len(out))
    out["split"] = np.where(t >= D0 + (n_days - 1) * DAY, "test", "train")
    out["t"] = t
    return out


def eta_three_days():
    df = spread(test_backtest.eta_dataset())
    last = df["split"] == "test"
    df.loc[last, "eta_s"] *= 1.3                      # the test day is slower than the medians say
    df["passed_at"] = df["t"] + df["eta_s"]
    return df


def risk_three_days():
    df = spread(test_backtest.risk_dataset())
    df["window_end"] = df["t"] + 900
    last = df["split"] == "test"
    df.loc[last, "avg_speed_kmh"] /= 2                # slower buses, same labels
    return df


@mock.patch.dict(eta_model.PRESETS, test_eta_model.SMALL_PRESETS, clear=True)
@mock.patch.dict(risk_model.PRESETS, test_risk_model.SMALL_PRESETS, clear=True)
class RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.datasets, self.models, self.out = root / "datasets", root / "models", root / "reports"
        history = features.History(meta={
            "features_version": features.FEATURES_VERSION, "risk_version": features.RISK_VERSION,
            "medians": "leave-one-day-out", "split_at": "2026-12-09T04:00:00+00:00",
            "lines": list(test_eta_model.LINES)})
        eta_path, _ = features.export(eta_three_days(), history, self.datasets, risk_df=risk_three_days())
        risk_path = eta_path.with_name(eta_path.name.replace("eta_", "risk_"))
        self.meta_paths = {}
        for name, module, path in (("eta", eta_model, eta_path), ("risk", risk_model, risk_path)):
            model, meta = test_eta_model.quiet(module.train_model, path, importance=False)
            self.meta_paths[name] = model.save(self.models, meta)[1]

    def tearDown(self):
        self.tmp.cleanup()

    def run_drift(self, min_day_samples=100):
        """The synthetic days have ~670 ETA samples: below the real threshold of 1 000."""
        with mock.patch.object(drift, "MIN_DAY_SAMPLES", min_day_samples):
            return test_eta_model.quiet(drift.run, self.meta_paths["eta"], self.meta_paths["risk"],
                                        self.datasets)

    def test_days_rules_and_model(self):
        r = self.run_drift()
        self.assertEqual(r["warnings"], [])
        days = r["days"]
        self.assertEqual([(d["day"], d["weekday"]) for d in days],
                         [("2026-12-07", "seg"), ("2026-12-08", "ter"), ("2026-12-09", "qua")])
        self.assertEqual([d["split"] for d in days], ["train", "train", "test"])
        # the model only on the test day; the rules and the labels on every day
        self.assertEqual([d["eta"]["model"]["n"] for d in days], [0, 0, days[2]["eta"]["n"]])
        self.assertIsNone(days[0]["risk"]["model"]["log_loss"])
        self.assertIsNotNone(days[2]["risk"]["model"]["log_loss"])
        self.assertTrue(all(d["eta"]["baseline_ahead"]["mae"] is not None for d in days))
        self.assertEqual(sum(d["eta"]["n"] for d in days), sum(r["inputs"]["eta_samples"].values()))
        # the slower test day: the medians underestimate much more
        self.assertLess(days[2]["eta"]["baseline"]["bias"], days[0]["eta"]["baseline"]["bias"] - 150)
        self.assertEqual(set(days[0]["eta"]["by_line"]), set(test_eta_model.LINES))

    def test_training_vs_test_shift(self):
        s = self.run_drift()["shift"]
        self.assertEqual(drift.psi_level(s["risk_features"]["avg_speed_kmh"]["psi"]), "significativa")
        self.assertEqual(drift.psi_level(s["risk_features"]["progress"]["psi"]), "estável")
        self.assertEqual(drift.psi_level(s["eta_features"]["line_ref"]["psi"]), "estável")
        self.assertEqual(s["eta_features"]["departure_delay_s"]["train"]["missing"], 1.0)
        self.assertGreater(s["labels"]["eta_s"]["test"]["median"], s["labels"]["eta_s"]["train"]["median"])
        self.assertIn("delay_event", s["labels"])

    def test_warns_about_in_sample_medians_and_small_days(self):
        path = self.meta_paths["eta"]
        meta = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**meta, "medians": "in-sample"}), encoding="utf-8")
        r = self.run_drift(min_day_samples=10_000)
        self.assertTrue(any(w.startswith("Medianas in-sample") for w in r["warnings"]), r["warnings"])
        self.assertTrue(any("2026-12-09" in w for w in r["warnings"] if w.startswith("Dias com menos")))

    def test_markdown_and_command_line(self):
        md = drift.report_markdown(self.run_drift())
        self.assertIn("- **Medianas + à frente, por dia**", md)
        for heading in ("## Em resumo", "## 1. ETA por dia de serviço", "## 2. Risco por dia de serviço",
                        "## 3. Por linha e dia de serviço", "### 4.3 Features do modelo de risco"):
            self.assertIn(heading, md)
        self.assertIn("2026-12-09 (qua) | teste", md)
        self.assertIn("`avg_speed_kmh`", md)
        self.assertIn("| `day_type` | 1,00 (média) | 1,00 (média) |", md)   # binary: the weekend share
        test_eta_model.quiet(drift.main, ["--models-dir", str(self.models), "--datasets-dir",
                                          str(self.datasets), "--out-dir", str(self.out)])
        self.assertEqual(len(list(self.out.glob("drift_*.md"))), 1)
        saved = json.loads(next(self.out.glob("drift_*.json")).read_text(encoding="utf-8"))
        self.assertEqual(saved["drift_version"], drift.DRIFT_VERSION)


if __name__ == "__main__":
    unittest.main()
