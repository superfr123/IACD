r"""
backtest.py — Backtest of the ETA and delay-risk models against observed passages (task T18).

Scores the saved *evaluation* models (eta_<stamp>.json and risk_<stamp>.json with role
"evaluation") on the test split of the datasets they were trained on, without refitting:
the final run is this script on the final models. Next to the training reports of
eta_model.py and risk_model.py it adds:

  * ETA
    - coverage by line and horizon: which test samples each predictor can serve. Our
      worker only predicts reports first fetched at most --staleness-s (300 s) after their
      recorded_at ("servable"); Countdown counts if its prediction is at most 300 s old;
    - the error on the common subset (model, medians + ahead and a fresh Countdown
      prediction for the same vehicle, stop and cutoff), and each predictor on its own;
    - 95% bootstrap intervals, resampling whole trips, for the MAE differences;
    - the error by day type and hour.
  * Delay risk
    - the report-level metrics of the model and of the API's reason rule;
    - a replay of the API's alert lifecycle (Api_service/app/main.py, T16) per bus over the
      test period, on the servable reports in the order they were first fetched;
    - the alerts matched with the delay episodes of the labels: episode precision and
      recall, false alerts per bus-hour and the lead time from the alert opening to the
      delay onset (delay_onset_s of features.py).

Definitions: docs/modelos.md §3. Writes backtest_<stamp>.md (in Portuguese, like the other
project documents) and backtest_<stamp>.json to <IACD_DATA_DIR>/reports/ or --out-dir.

Run:
    python Demo/backtest.py                       # newest evaluation models
    python Demo/backtest.py --eta-model C:\IACD_data\models\eta_<stamp>.json --risk-model C:\IACD_data\models\risk_<stamp>.json
    python Demo/backtest.py --out-dir reports     # the final run, committed with the code
"""
from __future__ import annotations

import argparse
import json
import platform
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import pandas as pd
import sklearn

try:
    import eta_model
    import features
    import matcher
    import risk_model
    from contract import DATA_DIR, DB_PATH, LIVE_MAX_STALENESS_S
except ModuleNotFoundError:  # imported as Demo.backtest from the repository root
    from Demo import eta_model, features, matcher, risk_model
    from Demo.contract import DATA_DIR, DB_PATH, LIVE_MAX_STALENESS_S

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

BACKTEST_VERSION = "t18.1"

# The API's defaults (Api_service/app/config.py): ALERT_RISK_MEDIUM, ALERT_RISK_HIGH,
# ALERT_CLEAR_MARGIN, ALERT_EXPIRE_S.
API_ALERTS = {"medium": 0.50, "high": 0.75, "clear_margin": 0.05, "expire_s": 300.0}
WARNING_S = features.RISK_HORIZON_S          # 900 s: the risk model's window = the warning window
EPISODE_MAX_GAP_S = LIVE_MAX_STALENESS_S     # a longer gap between two reports ends an episode
SEEN_LOOKBACK_S = 3600.0                     # fetches looked up before the test period
SWEEP = tuple(round(x, 2) for x in np.arange(0.10, 0.901, 0.05))
ETA_EXTRA = ("trip_key", "vehicle_ref", "atco_code")
RISK_EXTRA = ("trip_key", "vehicle_ref", "delay_onset_s")
DAY_TYPES = {0: "dia útil", 1: "fim de semana"}


def _iso(t: Optional[float]) -> Optional[str]:
    return None if t is None else eta_model._iso(t)


def _nanmin(*values) -> Optional[float]:
    vals = [v for v in values if v is not None and not np.isnan(v)]
    return min(vals) if vals else None


# --------------------------------------------------------------------------
# Models, datasets and first fetches
# --------------------------------------------------------------------------
def resolve_model(path: Optional[Path], models_dir: Path, prefix: str) -> Path:
    """The model's .json: the given one, or the newest evaluation model in models_dir."""
    if path is None:
        path = eta_model.latest_model(models_dir, role="evaluation", prefix=prefix)
        if path is None:
            raise SystemExit(f"ERROR: no evaluation {prefix}_*.json in {models_dir}; "
                             f"train one with {prefix}_model.py on a dataset with a test split")
    return Path(path).with_suffix(".json")


def load_test(meta: dict, datasets_dir: Path, loader: Callable, extra: tuple) -> tuple[pd.DataFrame, Path]:
    """The test split of the dataset an evaluation model was trained on."""
    if meta.get("role") != "evaluation":
        raise SystemExit(f"ERROR: {meta.get('model_version')} is a {meta.get('role')} model: "
                         "it has no test split; give an evaluation model")
    path = Path(datasets_dir) / meta["dataset_file"]
    if not path.exists():
        raise SystemExit(f"ERROR: {path} not found (dataset of {meta.get('model_version')})")
    df = loader(path, extra=extra)
    test = df[df["split"] == "test"].reset_index(drop=True)
    if test.empty:
        raise SystemExit(f"ERROR: {path.name} has no test rows")
    return test, path


def first_seen(db_path: Path, lines: list[str], since: float) -> pd.DataFrame:
    """First fetch of every distinct report of these lines fetched since `since`:
    vehicle_ref, t (recorded_at) and seen_at, as epoch seconds. BODS repeats a report in
    several fetches; the worker can predict it from the first one."""
    conn = matcher._connect(db_path, readonly=True)
    try:
        rows = conn.execute(
            "SELECT vehicle_ref, recorded_at, MIN(fetched_at) FROM vehicle_observations"
            f" WHERE line_ref IN ({','.join('?' * len(lines))}) AND fetched_at >= ?"
            " AND recorded_at IS NOT NULL AND vehicle_ref IS NOT NULL"
            " GROUP BY vehicle_ref, recorded_at",
            [*lines, datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")],
        ).fetchall()
    finally:
        conn.close()
    raw = pd.DataFrame([tuple(r) for r in rows], columns=["vehicle_ref", "recorded_at", "fetched_at"])
    seen = pd.DataFrame({"vehicle_ref": raw["vehicle_ref"].astype(str),
                         "t": eta_model._epoch(raw["recorded_at"]),
                         "seen_at": eta_model._epoch(raw["fetched_at"])})
    return seen.groupby(["vehicle_ref", "t"], as_index=False)["seen_at"].min()


def attach_seen(df: pd.DataFrame, seen: Optional[pd.DataFrame], staleness_s: float) -> int:
    """Add seen_at (first fetch; t itself without a database) and servable (first fetched at
    most staleness_s after t) to df in place. Returns the reports not found in the database."""
    if seen is None:
        df["seen_at"] = df["t"].to_numpy(dtype=np.float64)
        df["servable"] = True
        return 0
    keys = pd.DataFrame({"vehicle_ref": df["vehicle_ref"].astype(str).to_numpy(),
                         "t": df["t"].to_numpy(dtype=np.float64)})
    at = keys.merge(seen, on=["vehicle_ref", "t"], how="left")["seen_at"].to_numpy(dtype=np.float64)
    df["seen_at"] = at
    with np.errstate(invalid="ignore"):
        df["servable"] = (at - df["t"].to_numpy(dtype=np.float64)) <= staleness_s
    missing = np.isnan(at)
    return int(len(keys[missing].drop_duplicates()))


# --------------------------------------------------------------------------
# ETA
# --------------------------------------------------------------------------
def bootstrap_diff(groups, err_a, err_b, n_boot: int, seed: int) -> dict:
    """MAE(a) − MAE(b) on the same samples and its 95% percentile interval, resampling whole
    groups (trips) with replacement: the samples of one trip are correlated."""
    codes, uniques = pd.factorize(np.asarray(groups, dtype=object))
    k = len(uniques)
    out = {"n": int(len(codes)), "trips": int(k), "diff": None, "lo": None, "hi": None}
    if not k:
        return out
    cnt = np.bincount(codes, minlength=k).astype(np.float64)
    gap = (np.bincount(codes, weights=np.abs(err_a), minlength=k)
           - np.bincount(codes, weights=np.abs(err_b), minlength=k))
    out["diff"] = float(gap.sum() / cnt.sum())
    if n_boot and k > 1:
        w = np.random.default_rng(seed).multinomial(k, np.full(k, 1.0 / k), size=n_boot)
        d = (w @ gap) / (w @ cnt)
        out["lo"], out["hi"] = (float(x) for x in np.quantile(d, [0.025, 0.975]))
    return out


def coverage(df: pd.DataFrame, masks: dict) -> dict:
    """Share of the samples in each mask: overall, by line and by horizon bucket."""
    lines = np.asarray(df["line_ref"], dtype=object)
    buckets = eta_model.horizon_bucket(df["eta_s"].to_numpy(dtype=np.float64))

    def at(sel):
        n = int(sel.sum())
        return {"n": n, **{k: (float(m[sel].mean()) if n else None) for k, m in masks.items()}}
    return {"overall": at(np.ones(len(df), dtype=bool)),
            "by_line": {ln: at(lines == ln) for ln in eta_model.line_order(lines)},
            "by_horizon": {b: at(buckets == b) for b in eta_model.BUCKET_LABELS if (buckets == b).any()}}


def eta_backtest(test: pd.DataFrame, model: eta_model.EtaModel, n_boot: int, seed: int) -> dict:
    y = test["eta_s"].to_numpy(dtype=np.float64)
    base = eta_model.baselines(test)
    cd = test["countdown_eta_s"].to_numpy(dtype=np.float64)
    fresh = eta_model.fresh_countdown(test)
    servable = test["servable"].to_numpy(dtype=bool)
    has_hist = ~np.isnan(base["baseline_ahead"])       # hist_travel_s and ahead_delay_s present
    preds = {"model": model.predict(test), "baseline_ahead": base["baseline_ahead"],
             "baseline": base["baseline"], "countdown": np.where(fresh, np.clip(cd, 0.0, None), np.nan)}
    common = servable & has_hist & fresh
    own = {"model": servable, "baseline_ahead": servable & has_hist, "baseline": servable & has_hist,
           "countdown": fresh}
    buckets = eta_model.horizon_bucket(y)
    trips = test["trip_key"].to_numpy(dtype=object)
    err = {k: v - y for k, v in preds.items()}

    boot = {}
    for other in ("countdown", "baseline_ahead"):
        def diff(mask):
            return bootstrap_diff(trips[mask], err["model"][mask], err[other][mask], n_boot, seed)
        boot[f"model_vs_{other}"] = {
            "overall": diff(common),
            "by_horizon": {b: diff(common & (buckets == b)) for b in eta_model.BUCKET_LABELS
                           if (common & (buckets == b)).any()}}

    hours, days = test["hour"].to_numpy(dtype=int), test["day_type"].to_numpy(dtype=int)
    by_time = []
    for d in (0, 1):
        for h in range(24):
            m = common & (days == d) & (hours == h)
            if m.any():
                by_time.append({"day_type": d, "hour": h, "n": int(m.sum()),
                                **{k: eta_model.metrics(y[m], preds[k][m])["mae"]
                                   for k in ("model", "baseline_ahead", "countdown")}})
    age = test["countdown_age_s"].to_numpy(dtype=np.float64)
    return {
        "n": int(len(test)), "trips": int(len(pd.unique(trips))),
        "test_from": _iso(float(test["t"].min())), "test_to": _iso(float(test["t"].max())),
        "countdown_median_age_s": float(np.median(age[common])) if common.any() else None,
        "recomputed_test_mae": eta_model.metrics(y, preds["model"])["mae"],
        "coverage": coverage(test, {"model": servable, "medians": servable & has_hist,
                                    "countdown_any": ~np.isnan(cd), "countdown": fresh,
                                    "common": common}),
        "common": eta_model.breakdown(test, common, preds),
        "own": {k: eta_model.breakdown(test, m, {k: preds[k]}) for k, m in own.items()},
        "bootstrap": boot, "by_time": by_time,
    }


# --------------------------------------------------------------------------
# Delay risk: episodes, alert replay and matching
# --------------------------------------------------------------------------
def delay_episodes(test: pd.DataFrame, max_gap_s: float = EPISODE_MAX_GAP_S) -> list[dict]:
    """Runs of consecutive delay_event = 1 reports of one trip (a gap longer than max_gap_s
    ends a run). onset = the first report's t + delay_onset_s: when the delay over its window
    passed 120 s (t itself if the dataset has no delay_onset_s: a lower bound of the lead time)."""
    df = test.sort_values(["trip_key", "t"], kind="stable")
    trip = df["trip_key"].to_numpy(dtype=object)
    veh = df["vehicle_ref"].astype(str).to_numpy(dtype=object)
    line = np.asarray(df["line_ref"], dtype=object)
    t = df["t"].to_numpy(dtype=np.float64)
    ev = df["delay_event"].to_numpy(dtype=int)
    onset = (df["delay_onset_s"].to_numpy(dtype=np.float64) if "delay_onset_s" in df
             else np.full(len(df), np.nan))
    episodes, cur = [], None
    for i in range(len(df)):
        if cur is not None and (not ev[i] or trip[i] != trip[i - 1] or t[i] - t[i - 1] > max_gap_s):
            episodes.append(cur)
            cur = None
        if not ev[i]:
            continue
        if cur is None:
            known = not np.isnan(onset[i])
            cur = {"trip_key": trip[i], "vehicle_ref": veh[i], "line_ref": line[i], "start": t[i],
                   "end": t[i], "onset": t[i] + (onset[i] if known else 0.0), "onset_known": known}
        else:
            cur["end"] = t[i]
    if cur is not None:
        episodes.append(cur)
    return episodes


def replay(df: pd.DataFrame, score: np.ndarray, medium: float, high: float, clear_margin: float,
           expire_s: float, staleness_s: float) -> tuple[list[dict], np.ndarray]:
    """The API's alert lifecycle (Api_service/app/main.py, _evaluate_alert) replayed per bus,
    on the servable reports in the order they were first fetched (seen_at). One open alert
    per vehicle: risk ≥ medium opens or updates it, risk < medium − clear_margin closes it,
    risk in between keeps it (and refreshes it, as the API does since T18). The worker posts
    a report again every cycle until it is staleness_s old, so an alert expires expire_s
    after the earlier of the next report and that moment.

    Returns the alerts and, for each row of df, whether the bus had an open alert right
    after that report (False for the reports that were not served)."""
    veh = df["vehicle_ref"].astype(str).to_numpy(dtype=object)
    lines = np.asarray(df["line_ref"], dtype=object)
    t = df["t"].to_numpy(dtype=np.float64)
    seen = df["seen_at"].to_numpy(dtype=np.float64)
    score = np.asarray(score, dtype=np.float64)
    idx = np.flatnonzero(df["servable"].to_numpy(dtype=bool))
    order = pd.DataFrame({"v": veh[idx], "s": seen[idx], "t": t[idx]}).sort_values(
        ["v", "s", "t"], kind="stable").index.to_numpy()
    state = np.zeros(len(df), dtype=bool)
    alerts, cur = [], None
    for i in idx[order]:
        if cur is not None and cur["vehicle_ref"] != veh[i]:      # next bus: close the books
            cur.update(end=cur["refresh_until"] + expire_s, status="expired")
            alerts.append(cur)
            cur = None
        if cur is not None:
            last = min(seen[i], cur["refresh_until"])
            if seen[i] - last > expire_s:
                cur.update(end=last + expire_s, status="expired")
                alerts.append(cur)
                cur = None
        s = score[i]
        if s >= medium:
            level = "high" if s >= high else "medium"
            if cur is None:
                cur = {"vehicle_ref": veh[i], "line_ref": lines[i], "start": seen[i],
                       "level": level, "reports": 0}
            elif level == "high":
                cur["level"] = "high"
        elif cur is not None and s < medium - clear_margin:
            cur.update(end=seen[i], status="closed")
            alerts.append(cur)
            cur = None
        if cur is not None:
            cur["refresh_until"] = max(seen[i], t[i] + staleness_s)
            cur["reports"] += 1
            state[i] = True
    if cur is not None:
        cur.update(end=cur["refresh_until"] + expire_s, status="expired")
        alerts.append(cur)
    return alerts, state


def exposure(test: pd.DataFrame) -> dict:
    """Bus service in the test split, overall and by line: hours (sum of each trip's
    first-to-last report span) and the number of servable reports."""
    g = test.groupby("trip_key", observed=True).agg(t0=("t", "min"), t1=("t", "max"),
                                                    line=("line_ref", "first"))
    span = ((g["t1"] - g["t0"]) / 3600.0).to_numpy()
    trip_lines = np.asarray(g["line"], dtype=object)
    lines = np.asarray(test["line_ref"], dtype=object)
    servable = test["servable"].to_numpy(dtype=bool)
    out = {"all": {"hours": float(span.sum()), "reports": int(servable.sum())}}
    for ln in eta_model.line_order(lines):
        out[ln] = {"hours": float(span[trip_lines == ln].sum()),
                   "reports": int((servable & (lines == ln)).sum())}
    return out


def match(alerts: list[dict], episodes: list[dict], exp: dict,
          warning_s: float = WARNING_S) -> dict:
    """Episode-level metrics. An alert warns of an episode of the same bus when it is open at
    some time in [onset − warning_s, max(onset, episode end)]. Episode recall: early (the
    first warning alert opened at or before the onset) or late; lead time = onset − opening
    of the first warning alert, at most warning_s. Alert precision: share of the alerts that
    warn of at least one episode. exp: {"hours", "reports"} of exposure."""
    by_vehicle = defaultdict(list)
    for a in alerts:
        by_vehicle[a["vehicle_ref"]].append(a)
    confirmed = set()
    leads = []
    for e in episodes:
        lo, hi = e["onset"] - warning_s, max(e["onset"], e["end"])
        hits = [i for i, a in enumerate(by_vehicle.get(e["vehicle_ref"], ()))
                if a["start"] <= hi and a["end"] >= lo]
        if not hits:
            continue
        mine = by_vehicle[e["vehicle_ref"]]
        confirmed.update(id(mine[i]) for i in hits)
        leads.append(min(e["onset"] - min(mine[i]["start"] for i in hits), warning_s))
    n_a, n_e = len(alerts), len(episodes)
    n_conf = sum(id(a) in confirmed for a in alerts)
    lead = np.asarray(leads, dtype=np.float64)
    early = int((lead >= 0).sum())
    duration = np.asarray([a["end"] - a["start"] for a in alerts], dtype=np.float64)
    hours, reports = exp["hours"], exp["reports"]
    return {
        "alerts": n_a, "high": sum(a["level"] == "high" for a in alerts),
        "confirmed": n_conf, "precision": n_conf / n_a if n_a else None,
        "episodes": n_e, "detected": len(leads), "early": early, "late": len(leads) - early,
        "recall": len(leads) / n_e if n_e else None, "recall_early": early / n_e if n_e else None,
        "lead_s": ({"median": float(np.median(lead)), "p25": float(np.quantile(lead, 0.25)),
                    "p75": float(np.quantile(lead, 0.75)), "ge_120": float((lead >= 120).mean()),
                    "ge_300": float((lead >= 300).mean())} if len(lead) else None),
        "bus_hours": hours,
        "alerts_per_bus_hour": n_a / hours if hours else None,
        "false_per_bus_hour": (n_a - n_conf) / hours if hours else None,
        "mean_alert_min": float(duration.mean() / 60) if n_a else None,
        "reports_under_alert": sum(a["reports"] for a in alerts) / reports if reports else None,
    }


def alert_metrics(test: pd.DataFrame, alerts: list[dict], state: np.ndarray,
                  episodes: list[dict], exp: dict) -> dict:
    """match() overall and by line, plus report_state: flag_metrics of "the bus has an open
    alert after this report" against delay_event, on the servable reports. Unlike the
    episode precision, it tells a selective alert from one that is always open."""
    y = risk_model._y(test).astype(bool)
    lines = np.asarray(test["line_ref"], dtype=object)
    servable = test["servable"].to_numpy(dtype=bool)

    def one(a, e, x, sel):
        return {**match(a, e, x), "report_state": risk_model.flag_metrics(y[sel], state[sel])}
    out = {"overall": one(alerts, episodes, exp["all"], servable), "by_line": {}}
    for ln in (k for k in exp if k != "all"):
        out["by_line"][ln] = one([a for a in alerts if a["line_ref"] == ln],
                                 [e for e in episodes if e["line_ref"] == ln], exp[ln],
                                 servable & (lines == ln))
    return out


def risk_backtest(test: pd.DataFrame, model: risk_model.RiskModel, meta: dict, alerts: dict,
                  staleness_s: float) -> dict:
    y = risk_model._y(test)
    p = model.predict_proba(test)
    rule = risk_model.api_rule(test)
    rec = meta.get("recommended_thresholds") or {}
    episodes = delay_episodes(test)
    exp = exposure(test)
    kw = {"clear_margin": alerts["clear_margin"], "expire_s": alerts["expire_s"],
          "staleness_s": staleness_s}

    # The model at the API's and at the recommended thresholds; the API's reason rule; and a
    # bus always in alert, the reference for precision and recall when delays are frequent.
    sources = {"model_api": {"medium": alerts["medium"], "high": alerts["high"], "score": p}}
    if rec.get("medium") is not None:
        sources["model_recommended"] = {"medium": rec["medium"],
                                        "high": rec.get("high") or rec["medium"], "score": p}
    sources["api_rule"] = {"medium": 0.5, "high": 2.0, "score": rule.astype(np.float64)}
    sources["always"] = {"medium": 0.5, "high": 2.0, "score": np.ones(len(test))}
    replayed = {}
    for name, s in sources.items():
        found, state = replay(test, s["score"], s["medium"], s["high"], **kw)
        model_source = name.startswith("model")
        replayed[name] = {"medium": s["medium"] if model_source else None,
                          "high": s["high"] if model_source else None,
                          **alert_metrics(test, found, state, episodes, exp)}
    sweep = []
    y = y.astype(bool)
    servable = test["servable"].to_numpy(dtype=bool)
    for thr in SWEEP:
        found, state = replay(test, p, thr, max(thr, alerts["high"]), **kw)
        m = match(found, episodes, exp["all"])
        rs = risk_model.flag_metrics(y[servable], state[servable])
        sweep.append({"medium": thr, **{k: m[k] for k in ("alerts", "precision", "recall",
                                                          "recall_early", "false_per_bus_hour",
                                                          "reports_under_alert")},
                      "lead_median_s": m["lead_s"]["median"] if m["lead_s"] else None,
                      "report_precision": rs["precision"], "report_fpr": rs["fpr"]})

    flags = {"model_api": {"threshold": alerts["medium"],
                           **risk_model.flag_metrics(y, p >= alerts["medium"])}}
    if rec.get("medium") is not None:
        flags["model_recommended"] = {"threshold": rec["medium"],
                                      **risk_model.flag_metrics(y, p >= rec["medium"])}
    flags["api_rule"] = {"threshold": None, **risk_model.flag_metrics(y, rule)}
    servable = test["servable"].to_numpy(dtype=bool)
    first_fetch = (test["seen_at"] - test["t"]).to_numpy(dtype=np.float64)
    first_fetch = first_fetch[~np.isnan(first_fetch)]
    return {
        "n": int(len(test)), "trips": int(test["trip_key"].nunique()),
        "test_from": _iso(float(test["t"].min())), "test_to": _iso(float(test["t"].max())),
        "servable": float(servable.mean()),
        "first_fetch_s": ({"median": float(np.median(first_fetch)),
                           "p90": float(np.quantile(first_fetch, 0.9)),
                           "max": float(first_fetch.max())} if len(first_fetch) else None),
        "has_onset_column": "delay_onset_s" in test,
        "episodes": len(episodes), "episodes_without_onset": sum(not e["onset_known"] for e in episodes),
        "exposure": exp,
        "report_level": {"model": risk_model.classification_metrics(y, p), "flags": flags},
        "alerts": replayed, "sweep": sweep,
    }


# --------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------
def run(eta_path: Path, risk_path: Path, datasets_dir: Path, db_path: Optional[Path],
        alerts: dict = API_ALERTS, staleness_s: float = LIVE_MAX_STALENESS_S,
        n_boot: int = 1000, seed: int = 0, log: Callable[[str], None] = print) -> dict:
    warnings: list[str] = []
    eta, eta_meta = eta_model.EtaModel.load(eta_path)
    risk, risk_meta = risk_model.RiskModel.load(risk_path)
    eta_test, eta_ds = load_test(eta_meta, datasets_dir, eta_model.load_dataset, ETA_EXTRA)
    risk_test, risk_ds = load_test(risk_meta, datasets_dir, risk_model.load_dataset, RISK_EXTRA)
    log(f"ETA model {eta_meta.get('model_version')}: {len(eta_test):,} test samples of {eta_ds.name}")
    log(f"Risk model {risk_meta.get('model_version')}: {len(risk_test):,} test samples of {risk_ds.name}")

    if (eta_meta.get("history_file"), eta_meta.get("split_at")) != (risk_meta.get("history_file"),
                                                                    risk_meta.get("split_at")):
        warnings.append("Os modelos de ETA e de risco vêm de exportações diferentes "
                        f"({eta_meta.get('history_file')}, {risk_meta.get('history_file')}).")
    if eta_meta.get("features_version") != features.FEATURES_VERSION:
        warnings.append(f"Dataset com features {eta_meta.get('features_version')}; "
                        f"este código é {features.FEATURES_VERSION}.")
    if risk_meta.get("risk_version") != features.RISK_VERSION:
        warnings.append(f"Dataset de risco {risk_meta.get('risk_version')}; "
                        f"este código é {features.RISK_VERSION}.")
    if "delay_onset_s" not in risk_test:
        warnings.append("O dataset de risco não tem delay_onset_s: a antecedência é medida até ao "
                        "início do primeiro relato atrasado (um limite inferior).")

    seen = None
    if db_path is not None:
        lines = sorted({*(eta_meta.get("lines") or []), *(risk_meta.get("lines") or [])}
                       or set(eta_model.line_order(np.asarray(eta_test["line_ref"], dtype=object))),
                       key=matcher._line_key)
        since = _nanmin(float(eta_test["t"].min()), float(risk_test["t"].min())) - SEEN_LOOKBACK_S
        seen = first_seen(db_path, lines, since)
        log(f"First fetches of {len(seen):,} reports read from {db_path}")
    else:
        warnings.append("Sem base de dados (--no-db): todos os relatos contam como servidos a tempo, "
                        "e os alertas usam a hora do relato em vez da hora a que foi recebido.")
    for name, df in (("ETA", eta_test), ("risco", risk_test)):
        missing = attach_seen(df, seen, staleness_s)
        if missing:
            warnings.append(f"{missing} relatos do teste de {name} não estão na base de dados "
                            "(contam como não servidos).")

    started = time.monotonic()
    eta_result = eta_backtest(eta_test, eta, n_boot, seed)
    stored = (((eta_meta.get("metrics") or {}).get("test") or {}).get("overall") or {}).get("model", {}).get("mae")
    if stored is None or abs(stored - eta_result["recomputed_test_mae"]) > 1e-6:
        warnings.append(f"MAE de teste do modelo de ETA recalculado {eta_result['recomputed_test_mae']:.3f} s; "
                        f"o JSON do modelo diz {stored}: código, features ou bibliotecas mudaram.")
    log(f"ETA backtest in {time.monotonic() - started:.1f} s")

    started = time.monotonic()
    risk_result = risk_backtest(risk_test, risk, risk_meta, alerts, staleness_s)
    stored = ((risk_meta.get("metrics") or {}).get("test") or {}).get("overall", {}).get("log_loss")
    now = risk_result["report_level"]["model"]["log_loss"]
    if stored is None or abs(stored - now) > 1e-9:
        warnings.append(f"Perda logarítmica de teste do modelo de risco recalculada {now:.4f}; "
                        f"o JSON do modelo diz {stored}.")
    log(f"Risk backtest in {time.monotonic() - started:.1f} s")

    return {
        "backtest_version": BACKTEST_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "inputs": {
            "eta_model": eta_meta.get("model_version"), "eta_dataset": eta_ds.name,
            "risk_model": risk_meta.get("model_version"), "risk_dataset": risk_ds.name,
            "history_file": eta_meta.get("history_file"), "split_at": eta_meta.get("split_at"),
            "data_from": eta_meta.get("data_from"), "data_to": eta_meta.get("data_to"),
            "features_version": eta_meta.get("features_version"),
            "risk_version": risk_meta.get("risk_version"),
            "eta_config": f"{eta_meta.get('target')}/{eta_meta.get('preset')}",
            "risk_preset": risk_meta.get("preset"),
            "recommended_thresholds": risk_meta.get("recommended_thresholds"),
            "database": str(db_path) if db_path is not None else None,
        },
        "parameters": {**alerts, "staleness_s": staleness_s, "warning_s": WARNING_S,
                       "episode_max_gap_s": EPISODE_MAX_GAP_S,
                       "countdown_max_age_s": eta_model.COUNTDOWN_MAX_AGE_S,
                       "bootstrap": n_boot, "seed": seed},
        "warnings": warnings, "eta": eta_result, "risk": risk_result,
        "versions": {"python": platform.python_version(), "scikit-learn": sklearn.__version__,
                     "numpy": np.__version__, "pandas": pd.__version__},
    }


# --------------------------------------------------------------------------
# Report (Portuguese, like docs/)
# --------------------------------------------------------------------------
def _n(v, nd: int = 0) -> str:
    """A number in Portuguese style: 12 345,6; — when missing."""
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return "—"
    return f"{v:,.{nd}f}".replace(",", " ").replace(".", ",")


def _pct(v, nd: int = 0) -> str:
    return "—" if v is None else f"{_n(100 * v, nd)}%"


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    out = ["| " + " | ".join(header) + " |",
           "| :--- | " + " | ".join("---:" for _ in header[1:]) + " |"]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return out + [""]


PREDICTOR_PT = {"model": "Modelo", "baseline_ahead": "Medianas + à frente", "baseline": "Medianas",
                "countdown": "Countdown"}
SOURCE_PT = {"model_api": "Modelo, limiar da API", "model_recommended": "Modelo, limiar recomendado",
             "api_rule": "Regra dos motivos da API", "always": "Sempre em alerta (referência)"}


def _group_rows(block: dict, cells: Callable[[dict], list[str]]) -> list[list[str]]:
    rows = [["Todas", *cells(block["overall"])]]
    rows += [[f"Linha {ln}", *cells(v)] for ln, v in block["by_line"].items()]
    rows += [[b, *cells(v)] for b, v in block["by_horizon"].items()]
    return rows


def report_markdown(r: dict) -> str:
    i, p, e, k = r["inputs"], r["parameters"], r["eta"], r["risk"]
    out = [f"# Backtest ETA e risco (T18) — {r['created_at'][:16].replace('T', ' ')} UTC", "",
           f"Gerado por `Demo/backtest.py` {r['backtest_version']} (`docs/modelos.md` §3).", "",
           "## Entradas", "",
           f"- **Modelos de avaliação:** ETA `{i['eta_model']}` ({i['eta_config']}), "
           f"risco `{i['risk_model']}` ({i['risk_preset']}).",
           f"- **Datasets:** `{i['eta_dataset']}`, `{i['risk_dataset']}` (features {i['features_version']}, "
           f"risco {i['risk_version']}).",
           f"- **Dados:** {i['data_from']} a {i['data_to']}; teste a partir de {i['split_at']} "
           f"({_n(e['n'])} amostras de ETA em {_n(e['trips'])} viagens, {_n(k['n'])} relatos de risco).",
           f"- **Alertas:** limiar médio {_n(p['medium'], 2)}, alto {_n(p['high'], 2)}, margem de fecho "
           f"{_n(p['clear_margin'], 2)}, expiração {_n(p['expire_s'])} s; relatos servidos até "
           f"{_n(p['staleness_s'])} s depois do `recorded_at`; Countdown até {_n(p['countdown_max_age_s'])} s.",
           f"- **Base de dados:** `{i['database']}`." if i["database"] else "- **Base de dados:** não usada.",
           ""]
    if r["warnings"]:
        out += ["**Avisos:**", "", *[f"- {w}" for w in r["warnings"]], ""]

    out += ["## 1. ETA", "", "### 1.1 Cobertura", "",
            "Parte das amostras de teste que cada previsão consegue servir. *Modelo*: relato recebido "
            "a tempo (o worker só prevê relatos com até 300 s). *Countdown*: com qualquer idade e "
            "com até 300 s. *Comum*: modelo, medianas e Countdown recente ao mesmo tempo.", ""]
    out += _table(["Grupo", "n", "Modelo", "Medianas", "Countdown (todos)", "Countdown (≤ 300 s)", "Comum"],
                  _group_rows(e["coverage"], lambda c: [
                      _n(c["n"]), _pct(c["model"], 1), _pct(c["medians"], 1),
                      _pct(c["countdown_any"], 1), _pct(c["countdown"], 1), _pct(c["common"], 1)]))

    names = list(PREDICTOR_PT)
    out += ["### 1.2 Erro no subconjunto comum", "",
            "Mesmo veículo, paragem e instante de corte, contra a passagem observada. MAE em segundos; "
            f"idade mediana do Countdown {_n(e['countdown_median_age_s'])} s.", ""]
    out += _table(["Grupo", "n", *[f"MAE {PREDICTOR_PT[x]}" for x in names], "RMSE Modelo",
                   "RMSE Countdown", "Viés Modelo", "Viés Countdown"],
                  _group_rows(e["common"], lambda c: [
                      _n(c["model"]["n"]), *[_n(c[x]["mae"], 1) for x in names],
                      _n(c["model"]["rmse"], 1), _n(c["countdown"]["rmse"], 1),
                      _n(c["model"]["bias"], 1), _n(c["countdown"]["bias"], 1)]))

    out += ["### 1.3 Cada previsão na sua cobertura", ""]
    out += _table(["Previsão", "n", "MAE", "RMSE", "Viés", "Erro absoluto p90"],
                  [[PREDICTOR_PT[x], _n(m["n"]), _n(m["mae"], 1), _n(m["rmse"], 1), _n(m["bias"], 1),
                    _n(m["p90_ae"], 1)]
                   for x, blk in e["own"].items() for m in [blk["overall"][x]]])

    out += ["### 1.4 Incerteza (bootstrap por viagem)", "",
            f"Diferença de MAE no subconjunto comum (negativa = o modelo erra menos) e intervalo de "
            f"95% com {_n(p['bootstrap'])} reamostragens de viagens inteiras.", ""]
    rows = []
    for key, label in (("model_vs_countdown", "Modelo − Countdown"),
                       ("model_vs_baseline_ahead", "Modelo − medianas + à frente")):
        b = e["bootstrap"][key]
        for grp, v in [("Todas", b["overall"]), *b["by_horizon"].items()]:
            rows.append([f"{label}, {grp}", _n(v["n"]), _n(v["trips"]), _n(v["diff"], 1),
                         f"[{_n(v['lo'], 1)}; {_n(v['hi'], 1)}]"])
    out += _table(["Comparação", "n", "Viagens", "ΔMAE (s)", "IC 95%"], rows)

    out += ["### 1.5 Por tipo de dia e hora (Londres)", ""]
    out += _table(["Dia, hora", "n", "MAE Modelo", "MAE Medianas + à frente", "MAE Countdown"],
                  [[f"{DAY_TYPES[x['day_type']]}, {x['hour']:02d} h", _n(x["n"]), _n(x["model"], 1),
                    _n(x["baseline_ahead"], 1), _n(x["countdown"], 1)] for x in e["by_time"]])

    rl = k["report_level"]
    m = rl["model"]
    out += ["## 2. Risco de atraso", "", "### 2.1 Por relato", "",
            f"{_n(m['n'])} relatos, taxa do evento {_pct(m['rate'], 1)}; perda logarítmica "
            f"{_n(m['log_loss'], 3)}, Brier {_n(m['brier'], 3)}, ROC AUC {_n(m['roc_auc'], 3)}, "
            f"precisão média {_n(m['avg_precision'], 3)}.", ""]
    out += _table(["Regra", "Sinalizados", "Precisão", "Recall", "FPR"],
                  [[SOURCE_PT[name] + (f" ({_n(f['threshold'], 2)})" if f["threshold"] is not None else ""),
                    _pct(f["flagged"], 1), _pct(f["precision"]), _pct(f["recall"]), _pct(f["fpr"])]
                   for name, f in rl["flags"].items()])

    ff = k["first_fetch_s"] or {}
    out += ["### 2.2 Episódios e alertas", "",
            f"Ciclo de vida dos alertas da API repetido por autocarro, nos relatos servidos a tempo "
            f"({_pct(k['servable'], 1)} dos relatos de teste; cada relato chega pela primeira vez "
            f"{_n(ff.get('median'))} s depois do `recorded_at` em mediana, p90 {_n(ff.get('p90'))} s, "
            f"máximo {_n(ff.get('max'))} s), pela ordem a que foram recebidos.",
            "",
            f"- **Episódio de atraso:** relatos seguidos da mesma viagem com evento (atraso > 120 s "
            f"nos 15 min seguintes). Começa quando o atraso passa de 120 s. "
            f"{_n(k['episodes'])} episódios em {_n(k['exposure']['all']['hours'], 1)} horas de autocarro.",
            "- **Avisado:** um alerta do mesmo autocarro está aberto entre 15 min antes do início e o fim "
            "do episódio. *Antecipado* se abriu até ao início.",
            "- **Antecedência:** início do episódio − abertura do alerta, no máximo 15 min.",
            "- **Precisão dos alertas:** alertas que avisam pelo menos um episódio. *Falsos / hora*: "
            "os outros, por hora de autocarro.",
            "- **Por relato:** o autocarro tem um alerta aberto depois do relato, contra o evento desse "
            "relato. *Precisão*: relatos em alerta com evento. *FPR*: relatos sem evento em alerta.",
            "- **Sempre em alerta:** cada autocarro em alerta todo o tempo. Com eventos frequentes, só "
            "as métricas por relato o distinguem de um modelo seletivo.", ""]
    rows = []
    for name, a in k["alerts"].items():
        o, rs = a["overall"], a["overall"]["report_state"]
        thr = f" ({_n(a['medium'], 2)})" if a["medium"] is not None else ""
        lead = o["lead_s"] or {}
        rows.append([SOURCE_PT[name] + thr, _n(o["alerts"]), _pct(o["precision"]),
                     _n(o["false_per_bus_hour"], 2), _pct(o["recall"]), _pct(o["recall_early"]),
                     _n(lead.get("median"), 0), f"{_n(lead.get('p25'), 0)}–{_n(lead.get('p75'), 0)}",
                     _pct(lead.get("ge_300")), _pct(o["reports_under_alert"]),
                     _pct(rs["precision"]), _pct(rs["fpr"])])
    out += _table(["Fonte", "Alertas", "Precisão dos alertas", "Falsos / hora", "Recall",
                   "Recall antecipado", "Antecedência mediana (s)", "p25–p75 (s)", "≥ 5 min",
                   "Relatos em alerta", "Precisão por relato", "FPR por relato"], rows)

    out += ["### 2.3 Por linha", ""]
    rows = []
    for name, a in k["alerts"].items():
        for ln, o in a["by_line"].items():
            lead, rs = o["lead_s"] or {}, o["report_state"]
            rows.append([f"{SOURCE_PT[name]}, linha {ln}", _n(o["episodes"]), _n(o["alerts"]),
                         _pct(o["recall"]), _n(lead.get("median"), 0), _n(o["false_per_bus_hour"], 2),
                         _pct(rs["precision"]), _pct(rs["fpr"])])
    out += _table(["Fonte, linha", "Episódios", "Alertas", "Recall", "Antecedência mediana (s)",
                   "Falsos / hora", "Precisão por relato", "FPR por relato"], rows)

    out += ["### 2.4 Varrimento do limiar médio (só para informação)", "",
            "Os limiares escolhem-se na validação (`recommended_thresholds`), nunca no teste.", ""]
    out += _table(["Limiar", "Alertas", "Recall", "Recall antecipado", "Antecedência mediana (s)",
                   "Falsos / hora", "Relatos em alerta", "Precisão por relato", "FPR por relato"],
                  [[_n(s["medium"], 2), _n(s["alerts"]), _pct(s["recall"]), _pct(s["recall_early"]),
                    _n(s["lead_median_s"]), _n(s["false_per_bus_hour"], 2),
                    _pct(s["reports_under_alert"]), _pct(s["report_precision"]), _pct(s["report_fpr"])]
                   for s in k["sweep"]])

    out += ["## 3. Limitações", "",
            "- **Verdade observada.** As passagens são interpoladas entre relatos GPS (T07, "
            "intervalo mediano de 48 s), não são registos de chegada.",
            "- **Rótulo de risco.** O evento é um proxy (atraso do próprio autocarro face às medianas "
            "nos 15 min seguintes), não um atraso face ao horário.",
            "- **Countdown.** Só conta a previsão mais recente com até 300 s, emparelhada por veículo, "
            "paragem e instante (contrato §6).",
            "- **Relatos sem rótulo.** Janelas cortadas (fim do registo antes do fim da janela) ou com "
            "falhas não entram, nem no rótulo nem na repetição dos alertas.",
            "- **Repetição dos alertas.** Usa a hora da primeira receção de cada relato e ignora a "
            "duração do ciclo do worker (10 s).",
            "- **Medianas.** Até à t11.2, as medianas incluem a própria viagem no treino.",
            "- **Período.** Os resultados valem para o período de teste acima; uma semana completa "
            "cobre cada hora em dias úteis e fim de semana.", ""]
    return "\n".join(out)


def save(result: dict, markdown: str, out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    md_path, json_path = out_dir / f"backtest_{stamp}.md", out_dir / f"backtest_{stamp}.json"
    md_path.write_text(markdown, encoding="utf-8")
    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=1,
                                    default=eta_model._json_default), encoding="utf-8")
    return md_path, json_path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--eta-model", type=Path, help="evaluation eta_<stamp>.json (default: newest)")
    parser.add_argument("--risk-model", type=Path, help="evaluation risk_<stamp>.json (default: newest)")
    parser.add_argument("--models-dir", type=Path, default=DATA_DIR / "models")
    parser.add_argument("--datasets-dir", type=Path, default=DATA_DIR / "datasets")
    parser.add_argument("--db", type=Path, default=DB_PATH,
                        help=f"SQLite database for the first fetch of each report (default: {DB_PATH})")
    parser.add_argument("--no-db", action="store_true", help="every report counts as served on time")
    parser.add_argument("--medium", type=float, default=API_ALERTS["medium"], help="ALERT_RISK_MEDIUM")
    parser.add_argument("--high", type=float, default=API_ALERTS["high"], help="ALERT_RISK_HIGH")
    parser.add_argument("--clear-margin", type=float, default=API_ALERTS["clear_margin"],
                        help="ALERT_CLEAR_MARGIN")
    parser.add_argument("--expire-s", type=float, default=API_ALERTS["expire_s"], help="ALERT_EXPIRE_S")
    parser.add_argument("--staleness-s", type=float, default=LIVE_MAX_STALENESS_S,
                        help="the worker predicts reports up to this age")
    parser.add_argument("--bootstrap", type=int, default=1000, help="resamples (0 = no intervals)")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--out-dir", type=Path, default=DATA_DIR / "reports")
    parser.add_argument("--no-save", action="store_true", help="print the report only")
    args = parser.parse_args(argv)

    started = time.monotonic()
    result = run(resolve_model(args.eta_model, args.models_dir, "eta"),
                 resolve_model(args.risk_model, args.models_dir, "risk"),
                 args.datasets_dir, None if args.no_db else args.db,
                 {"medium": args.medium, "high": args.high, "clear_margin": args.clear_margin,
                  "expire_s": args.expire_s}, args.staleness_s, args.bootstrap, args.seed)
    markdown = report_markdown(result)
    print(markdown)
    if not args.no_save:
        md_path, json_path = save(result, markdown, args.out_dir)
        print(f"Wrote {md_path} and {json_path.name}")
    print(f"Done in {time.monotonic() - started:.1f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
