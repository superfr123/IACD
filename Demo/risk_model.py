"""
risk_model.py — Delay-risk model: calibrated classifier and evaluation (task T13).

Trains on a risk_<stamp>.csv.gz export of features.py: one sample per GPS report, label
delay_event = the bus's own delay over the next 15 min is above 120 s (contract §7,
definition 5; made operational in docs/modelos.md §2). The probability is the delay_risk
the worker (T17) sends to the API, which raises alerts above ALERT_RISK_MEDIUM / HIGH.

Model: scikit-learn HistGradientBoostingClassifier (log loss, NaN and categories handled
natively) on features.RISK_FEATURE_COLUMNS + line_ref and direction, with the presets of
eta_model.py. The training rows are split in time as in eta_model.py (validation = t ≥ V,
inner train = window end before V): every preset is fitted on the inner train and scored
by ROC AUC on the validation (ranking quality: the calibration fixes the probabilities
afterwards, so raw log loss would favour a timid model); the best one is calibrated on the
validation with an isotonic regression. The final model is that inner model plus the calibration (it is not
refitted on the whole training split: the calibration must come from data the model did
not see). Recommended alert thresholds come from the validation: maximum F1 (medium) and
maximum F0.5 (high).

On the test split it reports log loss, Brier, ROC AUC and average precision against a
constant base rate and against the API's current reason rule, a reliability table, and
precision / recall / false-positive rate at several thresholds, overall and by line.

Run:
    python Demo/risk_model.py                                        # newest risk dataset
    python Demo/risk_model.py --dataset C:\\IACD_data\\datasets\\risk_<stamp>.csv.gz --no-save
    python Demo/risk_model.py --dataset <--test-frac 0 export> --from C:\\IACD_data\\models\\risk_<stamp>.json
Writes <IACD_DATA_DIR>/models/risk_<stamp>.joblib and risk_<stamp>.json.
"""
from __future__ import annotations

import argparse
import json
import platform
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import joblib
import numpy as np
import pandas as pd
import sklearn
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.isotonic import IsotonicRegression
from sklearn.metrics import average_precision_score, brier_score_loss, log_loss, roc_auc_score

try:
    import eta_model
    import features
    import matcher
    from contract import DATA_DIR
except ModuleNotFoundError:  # imported as Demo.risk_model from the repository root
    from Demo import eta_model, features, matcher
    from Demo.contract import DATA_DIR

# Stored in every artifact. Change it when the training or the artifact format changes.
MODEL_VERSION = "t13.1"

NUMERIC_FEATURES = features.RISK_FEATURE_COLUMNS
CATEGORICAL_FEATURES = features.CATEGORICAL_FEATURES
FEATURES = (*NUMERIC_FEATURES, *CATEGORICAL_FEATURES)
PRESETS = eta_model.PRESETS                      # the same three presets as the ETA model
SELECT_MAX_ROWS = eta_model.SELECT_MAX_ROWS
IMPORTANCE_ROWS = eta_model.IMPORTANCE_ROWS
IMPORTANCE_REPEATS = eta_model.IMPORTANCE_REPEATS
THRESHOLDS = (0.2, 0.3, 0.4, 0.5, 0.6, 0.75)
THRESHOLD_GRID = tuple(round(x, 2) for x in np.arange(0.05, 0.951, 0.01))
RELIABILITY_BINS = 10
EPS = 1e-6
# The API's reason rule (Api_service/.env.example: ALERT_LOW_SPEED_KMH,
# ALERT_MIN_SEGMENT_DELAY_S, ALERT_HEADWAY_RATIO), used as a baseline classifier.
API_RULE = {"avg_speed_kmh": 8.0, "segment_delay_s": 60.0, "headway_ratio": 1.5}
DATASET_COLUMNS = ("t", "window_end", "split", "future_delay_s", "delay_event", *FEATURES)


# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------
def load_dataset(path: Path, extra: tuple = ()) -> pd.DataFrame:
    """The columns the model needs from a risk_<stamp>.csv.gz export, plus those of extra
    that the file has (the backtest's identifiers and delay_onset_s): t and window_end as
    epoch seconds; split, line_ref and direction as categories (of strings)."""
    df = pd.read_csv(path, usecols=lambda c: c in DATASET_COLUMNS or c in extra,
                     dtype=eta_model.STRING_DTYPES)
    missing = [c for c in DATASET_COLUMNS if c not in df.columns]
    if missing:
        raise SystemExit(f"ERROR: {path.name} has no column(s) {', '.join(missing)}")
    for c in ("t", "window_end"):
        df[c] = eta_model._epoch(df[c])
    df["delay_event"] = df["delay_event"].astype(int)
    return df


def _y(df: pd.DataFrame) -> np.ndarray:
    return df["delay_event"].to_numpy(dtype=int)


# --------------------------------------------------------------------------
# Model
# --------------------------------------------------------------------------
class RiskModel:
    """HistGradientBoostingClassifier, its fixed categories and an isotonic calibration."""

    def __init__(self, params: dict, categories: dict, estimator=None, calibrator=None):
        self.params = dict(params)
        self.categories = {k: list(v) for k, v in categories.items()}
        self.estimator = estimator
        self.calibrator = calibrator
        self.unused_features: list[str] = []

    def fit(self, df: pd.DataFrame) -> "RiskModel":
        y = _y(df)
        if len(np.unique(y)) < 2:
            raise SystemExit("ERROR: the training rows have only one class of delay_event")
        X, self.unused_features = eta_model.training_matrix(df, self.categories, NUMERIC_FEATURES)
        est = HistGradientBoostingClassifier(loss="log_loss", categorical_features="from_dtype",
                                             early_stopping=False, random_state=0, **self.params)
        est.fit(X, y)
        self.estimator, self.calibrator = est, None
        return self

    def raw_proba(self, df: pd.DataFrame) -> np.ndarray:
        if self.estimator is None:
            raise RuntimeError("the model is not fitted")
        X = eta_model.prepare_X(df, self.categories, NUMERIC_FEATURES)
        return self.estimator.predict_proba(X)[:, 1]

    def calibrate(self, df: pd.DataFrame) -> "RiskModel":
        """Isotonic map from the raw probabilities on df (unseen in fit) to its outcomes."""
        iso = IsotonicRegression(y_min=0.0, y_max=1.0, out_of_bounds="clip")
        iso.fit(self.raw_proba(df), _y(df))
        self.calibrator = iso
        return self

    def predict_proba(self, df: pd.DataFrame) -> np.ndarray:
        """Probability of a delay event in the next 15 min (the API's delay_risk)."""
        p = self.raw_proba(df)
        if self.calibrator is not None:
            p = self.calibrator.predict(p)
        return np.clip(p, 0.0, 1.0)

    def save(self, out_dir: Path, meta: dict) -> tuple[Path, Path, dict]:
        """Write risk_<stamp>.joblib and risk_<stamp>.json; return both paths and the metadata."""
        return eta_model.save_artifact(out_dir, "risk", MODEL_VERSION, {
            "params": self.params, "categories": self.categories, "features": list(FEATURES),
            "unused_features": self.unused_features, "estimator": self.estimator,
            "calibrator": self.calibrator}, meta)

    @classmethod
    def load(cls, path: Path) -> tuple["RiskModel", dict]:
        """Load from the .joblib or the .json path; returns the model and its metadata."""
        blob, meta = eta_model.load_artifact(path, FEATURES)
        model = cls(blob["params"], blob["categories"], blob["estimator"], blob["calibrator"])
        model.unused_features = list(blob.get("unused_features", []))
        return model, meta


# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------
def classification_metrics(y, p) -> dict:
    """n, event rate, log loss, Brier, ROC AUC and average precision (None when undefined)."""
    y, p = np.asarray(y, dtype=int), np.clip(np.asarray(p, dtype=np.float64), EPS, 1 - EPS)
    if not len(y):
        return {"n": 0, "rate": None, "log_loss": None, "brier": None, "roc_auc": None,
                "avg_precision": None}
    both = len(np.unique(y)) == 2
    return {"n": int(len(y)), "rate": float(y.mean()),
            "log_loss": float(log_loss(y, p, labels=[0, 1])),
            "brier": float(brier_score_loss(y, p)),
            "roc_auc": float(roc_auc_score(y, p)) if both else None,
            "avg_precision": float(average_precision_score(y, p)) if y.any() else None}


def flag_metrics(y, flagged) -> dict:
    """Share flagged, precision, recall, false-positive rate and F1 of boolean alerts."""
    y, f = np.asarray(y, dtype=bool), np.asarray(flagged, dtype=bool)
    tp, fp = int((f & y).sum()), int((f & ~y).sum())
    pos, neg = int(y.sum()), int((~y).sum())
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / pos if pos else None
    f1 = None
    if precision is not None and recall is not None:
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {"flagged": float(f.mean()) if len(f) else None, "precision": precision,
            "recall": recall, "fpr": fp / neg if neg else None, "f1": f1}


def best_threshold(y, p, beta: float = 1.0) -> Optional[float]:
    """Threshold of THRESHOLD_GRID with the largest F-beta (None if nothing is flagged)."""
    y, p = np.asarray(y, dtype=bool), np.asarray(p, dtype=np.float64)
    best, best_score = None, -1.0
    for thr in THRESHOLD_GRID:
        f = p >= thr
        tp = (f & y).sum()
        if not f.any() or not y.any():
            continue
        precision, recall = tp / f.sum(), tp / y.sum()
        if precision + recall == 0:
            continue
        score = (1 + beta ** 2) * precision * recall / (beta ** 2 * precision + recall)
        if score > best_score:
            best, best_score = thr, score
    return best


def reliability(y, p, bins: int = RELIABILITY_BINS) -> list[dict]:
    """Mean predicted probability and observed event rate per probability bin."""
    y, p = np.asarray(y, dtype=np.float64), np.asarray(p, dtype=np.float64)
    edges = np.linspace(0, 1, bins + 1)
    idx = np.clip(np.digitize(p, edges[1:-1]), 0, bins - 1)
    return [{"bin": f"{edges[b]:.1f}-{edges[b + 1]:.1f}", "n": int((idx == b).sum()),
             "predicted": float(p[idx == b].mean()), "observed": float(y[idx == b].mean())}
            for b in range(bins) if (idx == b).any()]


def api_rule(df: pd.DataFrame) -> np.ndarray:
    """The API's reason rule as a classifier: low speed, or segment delay, or headway
    irregularity (missing values do not flag)."""
    speed = pd.to_numeric(df["avg_speed_kmh"], errors="coerce").to_numpy(dtype=np.float64)
    delay = pd.to_numeric(df["segment_delay_s"], errors="coerce").to_numpy(dtype=np.float64)
    ratio = pd.to_numeric(df["headway_ratio"], errors="coerce").to_numpy(dtype=np.float64)
    with np.errstate(invalid="ignore"):
        return ((speed <= API_RULE["avg_speed_kmh"]) | (delay >= API_RULE["segment_delay_s"])
                | (ratio >= API_RULE["headway_ratio"]))


def evaluate(df: pd.DataFrame, p: np.ndarray, raw: np.ndarray, prior: float,
             thresholds: dict) -> dict:
    """Test metrics: overall and by line; raw vs calibrated; constant prior; API rule;
    reliability; alerts at THRESHOLDS and at the recommended thresholds."""
    y = _y(df)
    lines = np.asarray(df["line_ref"], dtype=object)
    line_order = sorted({v for v in lines if isinstance(v, str)}, key=matcher._line_key)
    overall = classification_metrics(y, p)
    const = classification_metrics(y, np.full(len(y), prior))
    named = {f"{name} {thr:.2f}": thr for name, thr in thresholds.items() if thr is not None}
    return {
        "overall": overall,
        "raw": classification_metrics(y, raw),
        "prior": {"rate": prior, **const},
        "brier_skill": (1 - overall["brier"] / const["brier"]) if const["brier"] else None,
        "by_line": {ln: classification_metrics(y[lines == ln], p[lines == ln])
                    for ln in line_order if (lines == ln).any()},
        "reliability": reliability(y, p),
        "api_rule": flag_metrics(y, api_rule(df)),
        "thresholds": {f"{thr:.2f}": flag_metrics(y, p >= thr) for thr in THRESHOLDS},
        "recommended": {k: flag_metrics(y, p >= thr) for k, thr in named.items()},
    }


def permutation_importance(model: RiskModel, df: pd.DataFrame, rows: int = IMPORTANCE_ROWS,
                           repeats: int = IMPORTANCE_REPEATS, seed: int = 0) -> dict:
    """Increase in log loss when one feature is shuffled (calibrated probabilities)."""
    rng = np.random.default_rng(seed)
    sub = (df.sample(n=rows, random_state=seed) if len(df) > rows else df).reset_index(drop=True)
    y = _y(sub)
    base = classification_metrics(y, model.predict_proba(sub))["log_loss"]
    out = {}
    for c in FEATURES:
        values = sub[c].to_numpy()
        increase = []
        for _ in range(repeats):
            shuffled = sub.copy()
            shuffled[c] = values[rng.permutation(len(sub))]
            increase.append(classification_metrics(y, model.predict_proba(shuffled))["log_loss"] - base)
        out[c] = float(np.mean(increase))
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


# --------------------------------------------------------------------------
# Training run
# --------------------------------------------------------------------------
def select_preset(inner: pd.DataFrame, val: pd.DataFrame, categories: dict,
                  max_rows: int = SELECT_MAX_ROWS,
                  log: Callable[[str], None] = print) -> tuple[RiskModel, str, list[dict]]:
    """Fit every preset on the inner train; keep the one with the highest validation ROC AUC
    (then the lowest raw log loss)."""
    fit_rows = inner.sample(n=max_rows, random_state=0) if len(inner) > max_rows else inner
    y = _y(val)
    candidates, best = [], None
    for name, params in PRESETS.items():
        started = time.monotonic()
        model = RiskModel(params, categories).fit(fit_rows)
        m = classification_metrics(y, model.raw_proba(val))
        fit_s = round(time.monotonic() - started, 1)
        candidates.append({"preset": name, "val_log_loss": m["log_loss"], "val_roc_auc": m["roc_auc"],
                           "val_avg_precision": m["avg_precision"], "fit_s": fit_s})
        log(f"  {name:8s} log loss {m['log_loss']:.4f}  AUC {_f(m['roc_auc'], 0, 3)}  "
            f"AP {_f(m['avg_precision'], 0, 3)}   ({fit_s} s)")
        key = (m["roc_auc"] if m["roc_auc"] is not None else 0.0, -m["log_loss"])
        if best is None or key > best[0]:
            best = (key, name, model)
    return best[2], best[1], candidates


def train_model(dataset: Path, preset: Optional[str] = None, from_meta: Optional[dict] = None,
                importance: bool = True, select_max_rows: int = SELECT_MAX_ROWS,
                log: Callable[[str], None] = print) -> tuple[RiskModel, dict]:
    """Fit on the inner train, calibrate on the validation period, evaluate on the test
    split (if any). Returns the model and the metadata to save with it."""
    df = load_dataset(dataset)
    hist_path = eta_model.history_path_for(dataset)
    hist_meta = (json.loads(hist_path.read_text(encoding="utf-8")).get("meta", {})
                 if hist_path.exists() else {})
    if not hist_path.exists():
        log(f"WARNING: {hist_path.name} not found; the worker needs it with this model")
    elif hist_meta.get("risk_version") != features.RISK_VERSION:
        log(f"WARNING: dataset built with risk features {hist_meta.get('risk_version')}, "
            f"this code is {features.RISK_VERSION}")

    train = df[df["split"] == "train"]
    test = df[df["split"] == "test"]
    if train.empty:
        raise SystemExit(f"ERROR: {dataset.name} has no training rows")
    role = "evaluation" if len(test) else "deployment"
    inner, val, v = eta_model.inner_split(train, end_col="window_end")
    if inner.empty or val.empty:
        raise SystemExit("ERROR: too little training data to hold out a validation period")
    categories = eta_model.default_categories(df)
    log(f"Dataset {dataset.name}: {len(train):,} train ({len(inner):,} inner train, "
        f"{len(val):,} validation from {eta_model._iso(v)}) and {len(test):,} test samples; "
        f"event rate {_y(train).mean():.1%} / {_y(val).mean():.1%} / "
        f"{(_y(test).mean() if len(test) else float('nan')):.1%}; role {role}")

    candidates = None
    if preset:
        model, source = RiskModel(PRESETS[preset], categories).fit(inner), "--preset"
    elif from_meta:
        preset = from_meta["preset"]
        model = RiskModel(from_meta["params"], categories).fit(inner)
        source = f"from {from_meta.get('model_version')}"
    elif role == "evaluation":
        log("Selection (validation ROC AUC; raw log loss and average precision for information):")
        model, preset, candidates = select_preset(inner, val, categories, select_max_rows, log)
        source = "selected on validation"
    else:
        raise SystemExit(f"ERROR: {dataset.name} has no test split (a --test-frac 0 export): "
                         "give --from <evaluation model .json> or --preset")
    log(f"Configuration {preset} ({source}); calibrated (isotonic) on {len(val):,} validation rows")
    if model.unused_features:
        log(f"WARNING: no value in the training data, so unused: {', '.join(model.unused_features)}")
    val_raw = model.raw_proba(val)
    model.calibrate(val)
    val_p = model.predict_proba(val)
    y_val = _y(val)
    thresholds = {"medium": best_threshold(y_val, val_p, beta=1.0),
                  "high": best_threshold(y_val, val_p, beta=0.5)}
    if thresholds["medium"] is not None and thresholds["high"] is not None:
        thresholds["high"] = max(thresholds["high"], thresholds["medium"])

    result = {"inner_train_in_sample": classification_metrics(_y(inner), model.predict_proba(inner)),
              "validation_raw": classification_metrics(y_val, val_raw),
              "validation": classification_metrics(y_val, val_p)}
    if len(test):
        result["test"] = evaluate(test, model.predict_proba(test), model.raw_proba(test),
                                  float(_y(inner).mean()), thresholds)
    imp = permutation_importance(model, test) if importance and len(test) else None

    meta = {
        "model_code_version": MODEL_VERSION, "role": role,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "dataset_file": dataset.name,
        "history_file": hist_path.name if hist_path.exists() else None,
        **{k: hist_meta.get(k) for k in ("features_version", "medians", "risk_version", "matcher_version",
                                         "arrivals_version", "lines", "risk_horizon_min",
                                         "delay_event_threshold_s", "split_at", "data_from",
                                         "data_to")},
        "preset": preset, "params": model.params, "config_source": source,
        "calibration": "isotonic on the validation period",
        "features": list(FEATURES), "categories": categories,
        "unused_features": model.unused_features,
        "rows": {"train": len(train), "inner_train": len(inner), "validation": len(val),
                 "test": len(test)},
        "validation_from": eta_model._iso(v),
        "selection": candidates, "recommended_thresholds": thresholds,
        "metrics": result, "importance_log_loss_increase": imp,
        "versions": {"python": platform.python_version(), "scikit-learn": sklearn.__version__,
                     "joblib": joblib.__version__, "numpy": np.__version__, "pandas": pd.__version__},
    }
    return model, meta


# --------------------------------------------------------------------------
# Printed report
# --------------------------------------------------------------------------
def _f(v, width: int = 7, nd: int = 3) -> str:
    return f"{'—':>{width}s}" if v is None else f"{v:>{width}.{nd}f}"


def _pct(v, width: int = 8) -> str:
    return f"{'—':>{width}s}" if v is None else f"{v:>{width}.1%}"


def report_lines(meta: dict) -> list[str]:
    m = meta["metrics"]
    out = []
    test = m.get("test")
    if test:
        o, raw, prior = test["overall"], test["raw"], test["prior"]
        out.append(f"Test ({o['n']:,} samples, event rate {o['rate']:.1%}): log loss {raw['log_loss']:.4f} "
                   f"raw → {o['log_loss']:.4f} calibrated (constant {prior['rate']:.1%}: "
                   f"{prior['log_loss']:.4f}); Brier {o['brier']:.4f} (constant {prior['brier']:.4f}, "
                   f"skill {_pct(test['brier_skill'], 0)}); ROC AUC {_f(o['roc_auc'], 0)}; "
                   f"average precision {_f(o['avg_precision'], 0)}")
        out.append(f"  {'':10s}{'n':>8s}{'rate':>8s}{'log loss':>10s}{'Brier':>8s}{'AUC':>8s}{'AP':>8s}")
        for label, r in [("all", o)] + [(f"line {k}", v) for k, v in test["by_line"].items()]:
            out.append(f"  {label:10s}{r['n']:>8,d}{_pct(r['rate'])}{_f(r['log_loss'], 10, 4)}"
                       f"{_f(r['brier'], 8, 4)}{_f(r['roc_auc'], 8)}{_f(r['avg_precision'], 8)}")
        out.append("Reliability on test (calibrated): " + ", ".join(
            f"{b['bin']} n {b['n']} pred {b['predicted']:.2f} obs {b['observed']:.2f}"
            for b in test["reliability"]))
        out.append(f"Alerts on test: {'':14s}{'flagged':>8s}{'precision':>10s}{'recall':>8s}"
                   f"{'FPR':>8s}{'F1':>8s}")
        rows = ([(f"risk ≥ {k}", r) for k, r in test["thresholds"].items()]
                + [(f"recommended {k}", r) for k, r in test["recommended"].items()]
                + [("API reason rule", test["api_rule"])])
        for label, r in rows:
            out.append(f"  {label:27s}{_pct(r['flagged'])}{_pct(r['precision'], 10)}{_pct(r['recall'])}"
                       f"{_pct(r['fpr'])}{_f(r['f1'], 8)}")
    rec = meta["recommended_thresholds"]
    out.append(f"Recommended API thresholds (validation): ALERT_RISK_MEDIUM {_f(rec['medium'], 0, 2)} "
               f"(max F1), ALERT_RISK_HIGH {_f(rec['high'], 0, 2)} (max F0.5)")
    three = " / ".join(_f(x, 0, 4) for x in (m["inner_train_in_sample"]["log_loss"],
                                             m["validation"]["log_loss"],
                                             test["overall"]["log_loss"] if test else None))
    out.append(f"Log loss inner train (in-sample) / validation (calibration data) / test: {three}")
    imp = meta.get("importance_log_loss_increase")
    if imp:
        out.append(f"Permutation importance (log-loss increase on ≤ {IMPORTANCE_ROWS:,} test rows): "
                   + ", ".join(f"{k} {v:.4f}" for k, v in imp.items()))
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dataset", type=Path, default=None,
                        help="risk_<stamp>.csv.gz from features.py (default: newest in "
                             f"{DATA_DIR / 'datasets'})")
    parser.add_argument("--out-dir", type=Path, default=DATA_DIR / "models")
    parser.add_argument("--preset", choices=sorted(PRESETS), help="skip the selection")
    parser.add_argument("--from", dest="from_json", type=Path, default=None,
                        help="reuse the preset of this evaluation model (.json)")
    parser.add_argument("--select-max-rows", type=int, default=SELECT_MAX_ROWS)
    parser.add_argument("--no-importance", action="store_true", help="skip permutation importance")
    parser.add_argument("--no-save", action="store_true", help="print the report only")
    args = parser.parse_args(argv)
    if args.from_json and args.preset:
        parser.error("--from excludes --preset")

    started = time.monotonic()
    dataset = args.dataset or eta_model.latest_dataset(DATA_DIR / "datasets", prefix="risk")
    from_meta = None
    if args.from_json:
        from_meta = json.loads(args.from_json.with_suffix(".json").read_text(encoding="utf-8"))
    model, meta = train_model(dataset, args.preset, from_meta, importance=not args.no_importance,
                              select_max_rows=args.select_max_rows)
    for line in report_lines(meta):
        print(line)
    if not args.no_save:
        model_path, meta_path, meta = model.save(args.out_dir, meta)
        print(f"Wrote {model_path} and {meta_path.name} (model_version {meta['model_version']})")
    print(f"Done in {time.monotonic() - started:.1f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
