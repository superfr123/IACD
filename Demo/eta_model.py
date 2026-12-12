"""
eta_model.py — ETA model: baseline, gradient boosting and evaluation (task T12).

Trains on a dataset exported by features.py (eta_<stamp>.csv.gz) and compares, on its
chronological test split, against the observed passages:
  * baseline: hist_travel_s, the sum of historical median segment times (no learning);
  * model: scikit-learn HistGradientBoostingRegressor on the 15 features of features.py
    (FEATURE_COLUMNS + CATEGORICAL_FEATURES), absolute-error loss, NaN handled natively;
  * TfL Countdown, on the samples with a Countdown prediction at most 300 s old.

The model choice never looks at the test split. The training rows are split again in time
(validation = cutoff t ≥ V, inner train = target passage before V, V = 80% quantile of
the training cutoff times); every candidate (target × preset) is fitted on the inner train
and scored on the validation; the best one is refitted on the whole training split.
Targets: "direct" predicts eta_s; "residual" predicts eta_s − hist_travel_s and adds
hist_travel_s back. Predictions are clipped at 0.

A dataset exported with --test-frac 0 has no test split. It trains the deployment model,
which the worker (T17) loads with that export's history_<stamp>.json, using the
configuration of an evaluation run (--from) or one given by hand (--preset and --target).

Run:
    python Demo/eta_model.py                                         # newest dataset
    python Demo/eta_model.py --dataset C:\\IACD_data\\datasets\\eta_<stamp>.csv.gz
    python Demo/eta_model.py --dataset <--test-frac 0 export> --from C:\\IACD_data\\models\\eta_<stamp>.json
Writes <IACD_DATA_DIR>/models/eta_<stamp>.joblib (the model) and eta_<stamp>.json (metadata
and metrics). Methods and results: docs/modelos.md.
"""
from __future__ import annotations

import argparse
import itertools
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
from sklearn.ensemble import HistGradientBoostingRegressor

try:
    import features
    import matcher
    from contract import DATA_DIR, LIVE_MAX_STALENESS_S
except ModuleNotFoundError:  # imported as Demo.eta_model from the repository root
    from Demo import features, matcher
    from Demo.contract import DATA_DIR, LIVE_MAX_STALENESS_S

# Stored in every artifact. Change it when the training or the artifact format changes.
MODEL_VERSION = "t12.1"

NUMERIC_FEATURES = features.FEATURE_COLUMNS
CATEGORICAL_FEATURES = features.CATEGORICAL_FEATURES
FEATURES = (*NUMERIC_FEATURES, *CATEGORICAL_FEATURES)
DIRECTIONS = ("inbound", "outbound")
TARGETS = ("direct", "residual")
LOSS = "absolute_error"         # MAE is the headline metric
PRESETS = {
    "light":  {"max_iter": 300, "learning_rate": 0.05, "max_leaf_nodes": 31,
               "min_samples_leaf": 50, "l2_regularization": 0.0},
    "medium": {"max_iter": 300, "learning_rate": 0.05, "max_depth": 6,
               "min_samples_leaf": 500, "l2_regularization": 1.0},
    "strong": {"max_iter": 200, "learning_rate": 0.05, "max_depth": 4,
               "min_samples_leaf": 2000, "l2_regularization": 1.0},
}
VALIDATION_FRAC = 0.2           # last 20% of the training cutoff times choose the model
SELECT_MAX_ROWS = 1_000_000     # candidates are fitted on at most this many inner-train rows
IMPORTANCE_ROWS = 20_000
IMPORTANCE_REPEATS = 3
HORIZON_BUCKETS_MIN = (0, 2, 5, 10, 15, 20, 30)
BUCKET_LABELS = tuple(f"{a}-{b} min" for a, b in zip(HORIZON_BUCKETS_MIN, HORIZON_BUCKETS_MIN[1:]))
COUNTDOWN_MAX_AGE_S = LIVE_MAX_STALENESS_S   # same freshness limit as the API (300 s)
DATASET_COLUMNS = ("t", "passed_at", "split", "eta_s", *FEATURES, *features.BASELINE_COLUMNS)


# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------
def _epoch(col: pd.Series) -> np.ndarray:
    ts = pd.to_datetime(col, utc=True, format="ISO8601")
    return (ts - pd.Timestamp(0, tz="UTC")).dt.total_seconds().to_numpy()


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


STRING_DTYPES = {"split": "category", "line_ref": "category", "direction": "category",
                 "trip_key": str, "vehicle_ref": str, "atco_code": str}


def load_dataset(path: Path, extra: tuple = ()) -> pd.DataFrame:
    """The columns the model needs from an eta_<stamp>.csv.gz export, plus those of extra
    that the file has (the backtest's identifiers): t and passed_at as epoch seconds;
    split, line_ref and direction as categories (of strings)."""
    df = pd.read_csv(path, usecols=lambda c: c in DATASET_COLUMNS or c in extra,
                     dtype=STRING_DTYPES)
    missing = [c for c in DATASET_COLUMNS
               if c not in df.columns and c not in features.BASELINE_COLUMNS]
    if missing:
        raise SystemExit(f"ERROR: {path.name} has no column(s) {', '.join(missing)}")
    for c in features.BASELINE_COLUMNS:
        if c not in df.columns:
            df[c] = np.nan
    for c in ("t", "passed_at"):
        df[c] = _epoch(df[c])
    return df


def latest_dataset(directory: Path, prefix: str = "eta") -> Path:
    found = sorted(directory.glob(f"{prefix}_*.csv.gz"))
    if not found:
        raise SystemExit(f"ERROR: no {prefix}_*.csv.gz in {directory}; run features.py first")
    return found[-1]


def history_path_for(dataset: Path) -> Path:
    """features.py writes eta_<stamp>.csv.gz, risk_<stamp>.csv.gz and history_<stamp>.json
    together."""
    stamp = dataset.name.split("_", 1)[1].removesuffix(".csv.gz")
    return dataset.with_name(f"history_{stamp}.json")


def default_categories(df: pd.DataFrame) -> dict:
    lines = {v for v in pd.unique(np.asarray(df["line_ref"], dtype=object)) if isinstance(v, str)}
    return {"line_ref": sorted(lines, key=matcher._line_key), "direction": list(DIRECTIONS)}


def prepare_X(df: pd.DataFrame, categories: dict,
              numeric: tuple = NUMERIC_FEATURES) -> pd.DataFrame:
    """Feature matrix: the numeric columns as float (missing → NaN), then line_ref and
    direction as categoricals with the model's fixed categories (unknown value → NaN).
    Used for training and by the worker (T17), on rows built from
    features.report_features and features.target_features (or risk_features)."""
    X = pd.DataFrame({c: pd.to_numeric(df[c], errors="coerce").to_numpy(dtype=np.float64)
                      for c in numeric}, index=df.index)
    for c in CATEGORICAL_FEATURES:
        X[c] = pd.Categorical(np.asarray(df[c], dtype=object), categories=categories[c])
    return X


def training_matrix(df: pd.DataFrame, categories: dict,
                    numeric: tuple = NUMERIC_FEATURES) -> tuple[pd.DataFrame, list[str]]:
    """prepare_X for fitting, and the numeric columns left unused. scikit-learn cannot bin a
    column that is NaN everywhere (e.g. departure_delay_s before any departure was
    observed); as a constant the trees never split on it, so its later values are ignored."""
    X = prepare_X(df, categories, numeric)
    unused = [c for c in numeric if X[c].isna().all()]
    X[unused] = 0.0
    return X, unused


# --------------------------------------------------------------------------
# Model
# --------------------------------------------------------------------------
class EtaModel:
    """HistGradientBoostingRegressor with its target mode and fixed categories."""

    def __init__(self, target: str, params: dict, categories: dict, estimator=None):
        if target not in TARGETS:
            raise ValueError(f"target must be one of {TARGETS}, not {target!r}")
        self.target = target
        self.params = dict(params)
        self.categories = {k: list(v) for k, v in categories.items()}
        self.estimator = estimator
        self.unused_features: list[str] = []

    def _offset(self, df: pd.DataFrame):
        if self.target == "residual":
            return pd.to_numeric(df["hist_travel_s"], errors="coerce").to_numpy(dtype=np.float64)
        return 0.0

    def fit(self, df: pd.DataFrame) -> "EtaModel":
        est = HistGradientBoostingRegressor(loss=LOSS, categorical_features="from_dtype",
                                            early_stopping=False, random_state=0, **self.params)
        X, self.unused_features = training_matrix(df, self.categories)
        y = df["eta_s"].to_numpy(dtype=np.float64) - self._offset(df)
        est.fit(X, y)
        self.estimator = est
        return self

    def predict(self, df: pd.DataFrame) -> np.ndarray:
        """ETA in seconds from the cutoff time, never negative."""
        if self.estimator is None:
            raise RuntimeError("the model is not fitted")
        raw = self.estimator.predict(prepare_X(df, self.categories)) + self._offset(df)
        return np.clip(raw, 0.0, None)

    def save(self, out_dir: Path, meta: dict) -> tuple[Path, Path, dict]:
        """Write eta_<stamp>.joblib and eta_<stamp>.json; return both paths and the metadata."""
        return save_artifact(out_dir, "eta", MODEL_VERSION, {
            "target": self.target, "params": self.params, "categories": self.categories,
            "features": list(FEATURES), "unused_features": self.unused_features,
            "estimator": self.estimator}, meta)

    @classmethod
    def load(cls, path: Path) -> tuple["EtaModel", dict]:
        """Load from the .joblib or the .json path; returns the model and its metadata."""
        blob, meta = load_artifact(path, FEATURES)
        model = cls(blob["target"], blob["params"], blob["categories"], blob["estimator"])
        model.unused_features = list(blob.get("unused_features", []))
        return model, meta


def save_artifact(out_dir: Path, prefix: str, code_version: str, blob: dict,
                  meta: dict) -> tuple[Path, Path, dict]:
    """Write <prefix>_<stamp>.joblib (blob) and <prefix>_<stamp>.json (meta, with
    model_version = <prefix>-<code_version>-<stamp>); never overwrites an artifact.
    The joblib file holds plain values and the scikit-learn objects, not a class of this
    project, so it loads whether the modules were imported as eta_model or Demo.eta_model."""
    out_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for i in itertools.count(1):
        stamp = now if i == 1 else f"{now}-{i}"
        model_path = out_dir / f"{prefix}_{stamp}.joblib"
        if not model_path.exists():
            break
    meta_path = model_path.with_suffix(".json")
    joblib.dump({"model_code_version": code_version, **blob}, model_path)
    meta = {"model_version": f"{prefix}-{code_version}-{stamp}", "model_file": model_path.name,
            **meta}
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1, default=_json_default),
                         encoding="utf-8")
    return model_path, meta_path, meta


def load_artifact(path: Path, features_expected: tuple) -> tuple[dict, dict]:
    """The joblib blob and the JSON metadata of an artifact, from either path."""
    path = Path(path)
    model_path = path.with_suffix(".joblib")
    meta_path = path.with_suffix(".json")
    blob = joblib.load(model_path)
    if list(blob["features"]) != list(features_expected):
        raise ValueError(f"{model_path.name} was trained on other features: {blob['features']}")
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    return blob, meta


def latest_model(models_dir: Path, role: Optional[str] = "deployment",
                 prefix: str = "eta") -> Optional[Path]:
    """Newest <prefix>_<stamp>.json in models_dir with this role (any role if None)."""
    for path in sorted(models_dir.glob(f"{prefix}_*.json"), reverse=True):
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if role is None or meta.get("role") == role:
            return path
    return None


def _json_default(o):
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.floating):
        return float(o)
    if isinstance(o, Path):
        return str(o)
    raise TypeError(f"not JSON serialisable: {type(o).__name__}")


# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------
def metrics(y, pred) -> dict:
    """n, MAE, RMSE, median and 90th percentile absolute error, bias (mean of pred − y)."""
    y, pred = np.asarray(y, dtype=np.float64), np.asarray(pred, dtype=np.float64)
    e = pred - y
    e = e[~np.isnan(e)]
    if not len(e):
        return {"n": 0, "mae": None, "rmse": None, "median_ae": None, "p90_ae": None, "bias": None}
    a = np.abs(e)
    return {"n": int(len(e)), "mae": float(a.mean()), "rmse": float(np.sqrt((e ** 2).mean())),
            "median_ae": float(np.median(a)), "p90_ae": float(np.quantile(a, 0.9)),
            "bias": float(e.mean())}


def horizon_bucket(eta_s) -> np.ndarray:
    """Bucket label of each observed ETA: (0, 2], (2, 5], ... (20, 30] min; None above 30."""
    cut = pd.cut(np.asarray(eta_s, dtype=np.float64) / 60, bins=list(HORIZON_BUCKETS_MIN),
                 labels=list(BUCKET_LABELS), right=True, include_lowest=True)
    return np.asarray(cut.astype(object))


def line_order(lines: np.ndarray) -> list[str]:
    """The lines present, in the order 38, 73, 158."""
    return sorted({v for v in lines if isinstance(v, str)}, key=matcher._line_key)


def breakdown(df: pd.DataFrame, mask: np.ndarray, preds: dict) -> dict:
    """metrics of each prediction on the rows of mask: overall, by line and by horizon
    bucket (of the observed eta_s). Also used by the backtest (T18)."""
    y = df["eta_s"].to_numpy(dtype=np.float64)
    lines = np.asarray(df["line_ref"], dtype=object)
    buckets = horizon_bucket(y)

    def at(m):
        return {name: metrics(y[m], np.asarray(v, dtype=np.float64)[m]) for name, v in preds.items()}
    return {"overall": at(mask),
            "by_line": {ln: at(mask & (lines == ln)) for ln in line_order(lines)
                        if (mask & (lines == ln)).any()},
            "by_horizon": {b: at(mask & (buckets == b)) for b in BUCKET_LABELS
                           if (mask & (buckets == b)).any()}}


def fresh_countdown(df: pd.DataFrame) -> np.ndarray:
    """Samples with a Countdown prediction at most COUNTDOWN_MAX_AGE_S old."""
    cd = df["countdown_eta_s"].to_numpy(dtype=np.float64)
    age = df["countdown_age_s"].to_numpy(dtype=np.float64)
    with np.errstate(invalid="ignore"):
        return ~np.isnan(cd) & (age <= COUNTDOWN_MAX_AGE_S)


def evaluate(df: pd.DataFrame, preds: dict) -> dict:
    """Metrics of each prediction overall, by line and by horizon bucket; then the same on
    the samples with a Countdown prediction ≤ COUNTDOWN_MAX_AGE_S old, Countdown included."""
    out = breakdown(df, np.ones(len(df), dtype=bool), preds)
    cd = df["countdown_eta_s"].to_numpy(dtype=np.float64)
    age = df["countdown_age_s"].to_numpy(dtype=np.float64)
    fresh = fresh_countdown(df)
    out["countdown"] = {
        "max_age_s": COUNTDOWN_MAX_AGE_S, "n": int(fresh.sum()),
        "coverage": float(fresh.mean()) if len(df) else None,
        "median_age_s": float(np.median(age[fresh])) if fresh.any() else None,
        **breakdown(df, fresh, {**preds, "countdown": np.clip(cd, 0.0, None)}),
    }
    return out


def permutation_importance(model: EtaModel, df: pd.DataFrame, rows: int = IMPORTANCE_ROWS,
                           repeats: int = IMPORTANCE_REPEATS, seed: int = 0) -> dict:
    """Increase in MAE (s) when one feature is shuffled, through model.predict: for the
    residual target, shuffling hist_travel_s also shuffles the baseline added back."""
    rng = np.random.default_rng(seed)
    sub = (df.sample(n=rows, random_state=seed) if len(df) > rows else df).reset_index(drop=True)
    y = sub["eta_s"].to_numpy(dtype=np.float64)
    base = metrics(y, model.predict(sub))["mae"]
    out = {}
    for c in FEATURES:
        values = sub[c].to_numpy()
        increase = []
        for _ in range(repeats):
            shuffled = sub.copy()
            shuffled[c] = values[rng.permutation(len(sub))]
            increase.append(metrics(y, model.predict(shuffled))["mae"] - base)
        out[c] = float(np.mean(increase))
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


def baselines(df: pd.DataFrame) -> dict:
    """The two rules the model has to beat, clipped at 0: "baseline" = hist_travel_s
    (historical medians) and "baseline_ahead" = hist_travel_s + ahead_delay_s (medians
    corrected by the latest delay of other buses on the segments ahead)."""
    hist = pd.to_numeric(df["hist_travel_s"], errors="coerce").to_numpy(dtype=np.float64)
    ahead = pd.to_numeric(df["ahead_delay_s"], errors="coerce").to_numpy(dtype=np.float64)
    return {"baseline": np.clip(hist, 0.0, None), "baseline_ahead": np.clip(hist + ahead, 0.0, None)}


# --------------------------------------------------------------------------
# Model selection on a validation period inside the training split
# --------------------------------------------------------------------------
def inner_split(train: pd.DataFrame, frac: float = VALIDATION_FRAC, end_col: str = "passed_at"
                ) -> tuple[pd.DataFrame, pd.DataFrame, float]:
    """Same rule as the train/test split of features.py, inside the training rows:
    validation = t ≥ V, inner train = end_col < V (the target passage, or the end of the
    risk window); rows in between are dropped."""
    v = float(np.quantile(train["t"].to_numpy(), 1 - frac))
    return (train[train[end_col].to_numpy() < v], train[train["t"].to_numpy() >= v], v)


def select_config(train: pd.DataFrame, categories: dict, max_rows: int = SELECT_MAX_ROWS,
                  log: Callable[[str], None] = print) -> dict:
    inner, val, v = inner_split(train)
    if inner.empty or val.empty:
        raise SystemExit("ERROR: too little training data to hold out a validation period")
    fit_rows = inner.sample(n=max_rows, random_state=0) if len(inner) > max_rows else inner
    y = val["eta_s"].to_numpy(dtype=np.float64)
    base = {k: metrics(y, p)["mae"] for k, p in baselines(val).items()}
    log(f"Selection: validation from {_iso(v)} ({len(val):,} rows); candidates fitted on "
        f"{len(fit_rows):,} of {len(inner):,} inner-train rows; MAE of the medians "
        f"{base['baseline']:.1f} s, medians + ahead {base['baseline_ahead']:.1f} s")
    candidates = []
    for target in TARGETS:
        for name, params in PRESETS.items():
            started = time.monotonic()
            model = EtaModel(target, params, categories).fit(fit_rows)
            mae = metrics(y, model.predict(val))["mae"]
            fit_s = round(time.monotonic() - started, 1)
            candidates.append({"target": target, "preset": name, "val_mae": mae, "fit_s": fit_s})
            log(f"  {target + '/' + name:16s} MAE {mae:6.1f} s   ({fit_s} s)")
    best = min(candidates, key=lambda c: c["val_mae"])
    return {"validation_from": _iso(v), "inner_rows": len(inner), "fit_rows": len(fit_rows),
            "validation_rows": len(val), "baseline_val_mae": base["baseline"],
            "baseline_ahead_val_mae": base["baseline_ahead"], "candidates": candidates,
            "chosen": {"target": best["target"], "preset": best["preset"]}}


# --------------------------------------------------------------------------
# Training run
# --------------------------------------------------------------------------
def train_model(dataset: Path, preset: Optional[str] = None, target: Optional[str] = None,
                from_meta: Optional[dict] = None, importance: bool = True,
                select_max_rows: int = SELECT_MAX_ROWS,
                log: Callable[[str], None] = print) -> tuple[EtaModel, dict]:
    """Fit on the training split of a dataset and evaluate on its test split (if any).
    Returns the fitted model and the metadata to save with it."""
    df = load_dataset(dataset)
    hist_path = history_path_for(dataset)
    hist_meta = (json.loads(hist_path.read_text(encoding="utf-8")).get("meta", {})
                 if hist_path.exists() else {})
    if not hist_path.exists():
        log(f"WARNING: {hist_path.name} not found; the worker needs it with this model")
    elif hist_meta.get("features_version") != features.FEATURES_VERSION:
        log(f"WARNING: dataset built with features {hist_meta.get('features_version')}, "
            f"this code is {features.FEATURES_VERSION}")

    train = df[df["split"] == "train"]
    test = df[df["split"] == "test"]
    if train.empty:
        raise SystemExit(f"ERROR: {dataset.name} has no training rows")
    role = "evaluation" if len(test) else "deployment"
    categories = default_categories(df)
    log(f"Dataset {dataset.name}: {len(train):,} train and {len(test):,} test samples; "
        f"split at {hist_meta.get('split_at') or '— (all train)'}; role {role}")

    selection = None
    if preset or target:
        target, params, source = target, PRESETS[preset], "--preset/--target"
    elif from_meta:
        preset, target, params = from_meta["preset"], from_meta["target"], from_meta["params"]
        source = f"from {from_meta.get('model_version')}"
    elif role == "evaluation":
        selection = select_config(train, categories, select_max_rows, log)
        preset, target = selection["chosen"]["preset"], selection["chosen"]["target"]
        params, source = PRESETS[preset], "selected on validation"
    else:
        raise SystemExit(f"ERROR: {dataset.name} has no test split (a --test-frac 0 export): "
                         "give --from <evaluation model .json> or --preset and --target")
    log(f"Configuration {target}/{preset} ({source})")

    model = EtaModel(target, params, categories)
    started = time.monotonic()
    model.fit(train)
    fit_s = round(time.monotonic() - started, 1)
    log(f"Fitted on {len(train):,} training rows in {fit_s} s")
    if model.unused_features:
        log(f"WARNING: no value in the training data, so unused: {', '.join(model.unused_features)}")

    y_train = train["eta_s"].to_numpy(dtype=np.float64)
    result = {"train_in_sample": {**{k: metrics(y_train, p) for k, p in baselines(train).items()},
                                  "model": metrics(y_train, model.predict(train))}}
    if len(test):
        result["test"] = evaluate(test, {**baselines(test), "model": model.predict(test)})
    imp = permutation_importance(model, test) if importance and len(test) else None

    meta = {
        "model_code_version": MODEL_VERSION, "role": role,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "dataset_file": dataset.name,
        "history_file": hist_path.name if hist_path.exists() else None,
        **{k: hist_meta.get(k) for k in ("features_version", "medians", "matcher_version",
                                         "arrivals_version", "lines", "horizon_min", "split_at",
                                         "data_from", "data_to")},
        "target": target, "preset": preset, "params": params, "loss": LOSS,
        "config_source": source, "features": list(FEATURES), "categories": categories,
        "unused_features": model.unused_features,
        "rows": {"train": len(train), "test": len(test)}, "fit_s": fit_s,
        "selection": selection, "metrics": result,
        "countdown_max_age_s": COUNTDOWN_MAX_AGE_S,
        "importance_mae_increase_s": imp,
        "versions": {"python": platform.python_version(), "scikit-learn": sklearn.__version__,
                     "joblib": joblib.__version__, "numpy": np.__version__, "pandas": pd.__version__},
    }
    return model, meta


# --------------------------------------------------------------------------
# Printed report
# --------------------------------------------------------------------------
def _f(v, width: int = 9, nd: int = 1) -> str:
    return f"{'—':>{width}s}" if v is None else f"{v:>{width}.{nd}f}"


def _change(new, old) -> str:
    return f"{'—':>8s}" if new is None or not old else f"{(new - old) / old:>+8.1%}"


def report_lines(meta: dict) -> list[str]:
    m = meta["metrics"]
    out = []
    sel = meta.get("selection")
    chosen_val = None
    if sel:
        chosen_val = next(c["val_mae"] for c in sel["candidates"]
                          if (c["target"], c["preset"]) == (meta["target"], meta["preset"]))
    test = m.get("test")
    if test:
        out.append(f"Test ({meta['rows']['test']:,} samples). MAE in s of: median = hist_travel_s, "
                   "+ahead = hist_travel_s + ahead_delay_s, model; change = model vs median; "
                   "bias = mean of predicted − observed")
        out.append(f"  {'':12s}{'n':>9s}{'median':>9s}{'+ahead':>9s}{'model':>9s}{'change':>8s}"
                   f"{'RMSE':>9s}{'bias':>9s}{'med bias':>9s}")
        rows = ([("all", test["overall"])] + [(f"line {k}", v) for k, v in test["by_line"].items()]
                + list(test["by_horizon"].items()))
        for label, r in rows:
            b, a, mo = r["baseline"], r["baseline_ahead"], r["model"]
            out.append(f"  {label:12s}{mo['n']:>9,d}{_f(b['mae'])}{_f(a['mae'])}{_f(mo['mae'])}"
                       f"{_change(mo['mae'], b['mae'])}{_f(mo['rmse'])}{_f(mo['bias'])}"
                       f"{_f(b['bias'])}")
        cd = test["countdown"]
        out.append(f"Countdown: {cd['n']:,} test samples ({cd['coverage']:.1%}) have a prediction "
                   f"≤ {cd['max_age_s']:.0f} s old (median age {_f(cd['median_age_s'], 0, 0)} s). "
                   f"MAE in s on those samples:")
        if cd["n"]:
            out.append(f"  {'':12s}{'n':>9s}{'Countdown':>10s}{'median':>9s}{'+ahead':>9s}"
                       f"{'model':>9s}{'CD bias':>9s}{'bias':>9s}")
            rows = ([("all", cd["overall"])] + [(f"line {k}", v) for k, v in cd["by_line"].items()]
                    + list(cd["by_horizon"].items()))
            for label, r in rows:
                c, b, a, mo = r["countdown"], r["baseline"], r["baseline_ahead"], r["model"]
                out.append(f"  {label:12s}{mo['n']:>9,d}{_f(c['mae'], 10)}{_f(b['mae'])}"
                           f"{_f(a['mae'])}{_f(mo['mae'])}{_f(c['bias'])}{_f(mo['bias'])}")
    tr = m["train_in_sample"]
    overall = test["overall"] if test else {}
    test_mae = lambda k: overall[k]["mae"] if overall else None
    val_mae = lambda k: sel[f"{k}_val_mae"] if sel else None
    three = lambda *vs: " / ".join(_f(v, 0) for v in vs)
    out.append("MAE train (in-sample) / validation / test: "
               f"model {three(tr['model']['mae'], chosen_val, test_mae('model'))} s; "
               f"median {three(tr['baseline']['mae'], val_mae('baseline'), test_mae('baseline'))} s; "
               f"+ahead {three(tr['baseline_ahead']['mae'], val_mae('baseline_ahead'), test_mae('baseline_ahead'))} s")
    imp = meta.get("importance_mae_increase_s")
    if imp:
        out.append("Permutation importance (MAE increase in s on "
                   f"≤ {IMPORTANCE_ROWS:,} test rows): "
                   + ", ".join(f"{k} {v:.1f}" for k, v in imp.items()))
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dataset", type=Path, default=None,
                        help="eta_<stamp>.csv.gz from features.py (default: newest in "
                             f"{DATA_DIR / 'datasets'})")
    parser.add_argument("--out-dir", type=Path, default=DATA_DIR / "models")
    parser.add_argument("--preset", choices=sorted(PRESETS), help="skip the selection (with --target)")
    parser.add_argument("--target", choices=TARGETS, help="skip the selection (with --preset)")
    parser.add_argument("--from", dest="from_json", type=Path, default=None,
                        help="reuse the configuration of this evaluation model (.json)")
    parser.add_argument("--select-max-rows", type=int, default=SELECT_MAX_ROWS)
    parser.add_argument("--no-importance", action="store_true", help="skip permutation importance")
    parser.add_argument("--no-save", action="store_true", help="print the report only")
    args = parser.parse_args(argv)
    if (args.preset is None) != (args.target is None):
        parser.error("--preset and --target go together")
    if args.from_json and args.preset:
        parser.error("--from excludes --preset/--target")

    started = time.monotonic()
    dataset = args.dataset or latest_dataset(DATA_DIR / "datasets")
    from_meta = None
    if args.from_json:
        from_meta = json.loads(args.from_json.with_suffix(".json").read_text(encoding="utf-8"))
    model, meta = train_model(dataset, args.preset, args.target, from_meta,
                              importance=not args.no_importance,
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
