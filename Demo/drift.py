r"""
drift.py — Drift of the data and of the errors, day by day and from training to test (task T22).

Reads the saved *evaluation* models (eta_<stamp>.json and risk_<stamp>.json with role
"evaluation", as backtest.py does) and all the rows of the datasets they were trained on,
training and test. Nothing is refitted. It measures:

  * per service day (04:00-04:00 London, features.service_day) and split; a day cut by the
    split time gives a training row and a test row, so every number of a row is measured on
    the same samples:
    - ETA: samples and trips; the error of the two rules (historical medians, and medians +
      the delay ahead) and of a Countdown prediction at most 300 s old; the model only on
      the test rows, since on training rows it would be measured in-sample. With
      leave-one-day-out medians (features t11.2) the rules are measured out-of-day on the
      training days too, so every day is comparable;
    - risk: reports, the delay-event rate, future_delay_s, and the model on the test rows;
  * per line, service day and split: the delay-event rate and the medians + ahead MAE;
  * training vs test: for each model feature and label, the mean, the median, the share
    missing and the population stability index (PSI).

Definitions: docs/relatorio_ml.md §7. Writes drift_<stamp>.md (in Portuguese, like the other
project documents) and drift_<stamp>.json to <IACD_DATA_DIR>/reports/ or --out-dir.

Run:
    python Demo/drift.py                          # newest evaluation models
    python Demo/drift.py --eta-model C:\IACD_data\models\eta_<stamp>.json --risk-model C:\IACD_data\models\risk_<stamp>.json
    python Demo/drift.py --no-save                # print the report only
"""
from __future__ import annotations

import argparse
import math
import platform
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import pandas as pd
import sklearn

try:
    import backtest
    import eta_model
    import features
    import risk_model
    from contract import DATA_DIR
    from report_md import num as _n, pct as _pct, save as _save, table as _table
except ModuleNotFoundError:  # imported as Demo.drift from the repository root
    from Demo import backtest, eta_model, features, risk_model
    from Demo.contract import DATA_DIR
    from Demo.report_md import num as _n, pct as _pct, save as _save, table as _table

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

DRIFT_VERSION = "t22.2"
PSI_BINS = 10            # quantile bins of the training values (ties merged) ...
PSI_FLOOR = 1e-4         # ... share given to an empty bin, so that the logarithm is defined
PSI_LEVELS = ((0.10, "estável"), (0.25, "moderada"), (math.inf, "significativa"))
MIN_DAY_SAMPLES = 1000   # days with fewer ETA samples are flagged as unreliable
MISSING = "<em falta>"
MEAN_COLUMNS = ("day_type",)   # binary: the report shows the mean (weekend share), not the median
WEEKDAYS_PT = ("seg", "ter", "qua", "qui", "sex", "sáb", "dom")
SPLIT_PT = {"train": "treino", "test": "teste"}
ETA_EXTRA = ("trip_key",)


# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------
def load_full(meta: dict, datasets_dir: Path, loader: Callable, extra: tuple) -> tuple[pd.DataFrame, Path]:
    """All the rows, training and test, of the dataset an evaluation model was trained on."""
    if meta.get("role") != "evaluation":
        raise SystemExit(f"ERROR: {meta.get('model_version')} is a {meta.get('role')} model: "
                         "it has no test split; give an evaluation model")
    path = Path(datasets_dir) / meta["dataset_file"]
    if not path.exists():
        raise SystemExit(f"ERROR: {path} not found (dataset of {meta.get('model_version')})")
    df = loader(path, extra=extra)
    if not (df["split"] == "test").any():
        raise SystemExit(f"ERROR: {path.name} has no test rows")
    return df, path


def service_days(t) -> np.ndarray:
    """features.service_day of each time (epoch seconds) as a date ordinal; computed once
    per distinct hour."""
    hours = np.floor(np.asarray(t, dtype=np.float64) / 3600).astype(np.int64)
    uniq, inv = np.unique(hours, return_inverse=True)
    return np.array([features.service_day(h * 3600.0) for h in uniq], dtype=np.int64)[inv]


# --------------------------------------------------------------------------
# Population stability index
# --------------------------------------------------------------------------
def _psi(e_counts: np.ndarray, a_counts: np.ndarray) -> float:
    e = np.clip(e_counts / e_counts.sum(), PSI_FLOOR, None)
    a = np.clip(a_counts / a_counts.sum(), PSI_FLOOR, None)
    return float(np.sum((a - e) * np.log(a / e)))


def psi(expected, actual, bins: int = PSI_BINS) -> Optional[float]:
    """Population stability index of actual (test) against expected (training), for numbers
    with NaN = missing. Bins: the quantiles of the expected values (ties merged), one bin
    below the expected minimum, one above the expected maximum, and one for missing values.
    0 = the same distribution; None when either side is empty."""
    e = np.asarray(expected, dtype=np.float64)
    a = np.asarray(actual, dtype=np.float64)
    if not len(e) or not len(a):
        return None
    e_ok, a_ok = e[~np.isnan(e)], a[~np.isnan(a)]
    if len(e_ok):
        edges = np.unique(np.quantile(e_ok, np.linspace(0, 1, bins + 1)[1:-1]))
        lo, hi = e_ok.min(), e_ok.max()
    else:
        edges, lo, hi = np.empty(0), math.inf, -math.inf   # every value is out of range
    n_bins = len(edges) + 3

    def counts(ok: np.ndarray, total: int) -> np.ndarray:
        # bins (previous edge, edge]: a quantile equal to the minimum (a tied or binary
        # feature) keeps its own bin; side="right" put 0 and 1 of day_type together (t22.1)
        idx = np.searchsorted(edges, ok, side="left") + 1
        idx[ok < lo] = 0
        idx[ok > hi] = n_bins - 1
        return np.append(np.bincount(idx, minlength=n_bins).astype(np.float64), total - len(ok))
    return _psi(counts(e_ok, len(e)), counts(a_ok, len(a)))


def psi_categories(expected, actual) -> Optional[float]:
    """PSI over categories; a missing value is one more category."""
    e = pd.Series(np.asarray(expected, dtype=object)).fillna(MISSING).value_counts()
    a = pd.Series(np.asarray(actual, dtype=object)).fillna(MISSING).value_counts()
    if e.empty or a.empty:
        return None
    cats = e.index.union(a.index)
    return _psi(e.reindex(cats, fill_value=0).to_numpy(np.float64),
                a.reindex(cats, fill_value=0).to_numpy(np.float64))


def psi_level(v: Optional[float]) -> str:
    """< 0.10 stable, 0.10–0.25 moderate, ≥ 0.25 significant (the usual reading)."""
    if v is None:
        return "—"
    return next(label for limit, label in PSI_LEVELS if v < limit)


def _stats(v: np.ndarray) -> dict:
    ok = v[~np.isnan(v)]
    return {"n": int(len(v)), "missing": float(1 - len(ok) / len(v)) if len(v) else None,
            "mean": float(ok.mean()) if len(ok) else None,
            "median": float(np.median(ok)) if len(ok) else None}


def shift(train: pd.DataFrame, test: pd.DataFrame, numeric, categorical=()) -> dict:
    """Per column: the training and test stats and the PSI of test against training."""
    out = {}
    for c in numeric:
        tr = pd.to_numeric(train[c], errors="coerce").to_numpy(np.float64)
        te = pd.to_numeric(test[c], errors="coerce").to_numpy(np.float64)
        out[c] = {"train": _stats(tr), "test": _stats(te), "psi": psi(tr, te)}
    for c in categorical:
        tr, te = np.asarray(train[c], dtype=object), np.asarray(test[c], dtype=object)
        out[c] = {"train": {"n": len(tr), "missing": float(pd.isna(tr).mean()) if len(tr) else None},
                  "test": {"n": len(te), "missing": float(pd.isna(te).mean()) if len(te) else None},
                  "psi": psi_categories(tr, te)}
    return out


# --------------------------------------------------------------------------
# Per service day
# --------------------------------------------------------------------------
def _groups(df: pd.DataFrame):
    """((service day ordinal, split), row mask) of every day and split present, by day and
    training first: a day cut by the split time gives two groups."""
    days = service_days(df["t"])
    split = np.asarray(df["split"], dtype=object)
    groups = pd.DataFrame({"day": days, "split": split}).groupby(["day", "split"], sort=False).indices
    for d, s in sorted(groups, key=lambda k: (k[0], k[1] != "train", k[1])):
        m = np.zeros(len(df), dtype=bool)
        m[groups[(d, s)]] = True
        yield (int(d), s), m


def eta_days(df: pd.DataFrame, model: eta_model.EtaModel) -> tuple[dict, Optional[float]]:
    """Per service day and split: the rules and Countdown, and the model on the test rows.
    Also returns the model's MAE on all the test samples."""
    y = df["eta_s"].to_numpy(np.float64)
    rules = eta_model.baselines(df)
    test = np.asarray(df["split"], dtype=object) == "test"
    pred = np.full(len(df), np.nan)
    if test.any():
        pred[test] = model.predict(df[test])
    fresh = eta_model.fresh_countdown(df)
    cd = np.clip(df["countdown_eta_s"].to_numpy(np.float64), 0.0, None)
    trips = np.asarray(df["trip_key"], dtype=object) if "trip_key" in df else None
    lines = np.asarray(df["line_ref"], dtype=object)
    out = {}
    for key, m in _groups(df):
        mt, mc = m & test, m & fresh
        out[key] = {
            "n": int(m.sum()), "trips": len(set(trips[m])) if trips is not None else None,
            "baseline": eta_model.metrics(y[m], rules["baseline"][m]),
            "baseline_ahead": eta_model.metrics(y[m], rules["baseline_ahead"][m]),
            "model": eta_model.metrics(y[mt], pred[mt]),
            "countdown": {"coverage": float(mc.sum() / m.sum()), **eta_model.metrics(y[mc], cd[mc])},
            "by_line": {ln: {"n": int((m & (lines == ln)).sum()),
                             "baseline_ahead_mae": eta_model.metrics(
                                 y[m & (lines == ln)], rules["baseline_ahead"][m & (lines == ln)])["mae"]}
                        for ln in eta_model.line_order(lines[m])},
        }
    return out, eta_model.metrics(y[test], pred[test])["mae"]


def risk_days(df: pd.DataFrame, model: risk_model.RiskModel) -> tuple[dict, Optional[float]]:
    """Per service day and split: the labels, and the model on the test rows. Also returns
    the model's log loss on all the test reports."""
    y = df["delay_event"].to_numpy(int)
    future = df["future_delay_s"].to_numpy(np.float64)
    test = np.asarray(df["split"], dtype=object) == "test"
    p = np.full(len(df), np.nan)
    if test.any():
        p[test] = model.predict_proba(df[test])
    lines = np.asarray(df["line_ref"], dtype=object)
    out = {}
    for key, m in _groups(df):
        mt = m & test
        ok = m & ~np.isnan(future)
        out[key] = {
            "n": int(m.sum()), "event_rate": float(y[m].mean()),
            "future_delay_median_s": float(np.median(future[ok])) if ok.any() else None,
            "future_delay_p90_s": float(np.quantile(future[ok], 0.9)) if ok.any() else None,
            "model": {**risk_model.classification_metrics(y[mt], p[mt]),
                      "mean_p": float(p[mt].mean()) if mt.any() else None},
            "by_line": {ln: {"n": int((m & (lines == ln)).sum()),
                             "event_rate": float(y[m & (lines == ln)].mean())}
                        for ln in eta_model.line_order(lines[m])},
        }
    overall = risk_model.classification_metrics(y[test], p[test])["log_loss"] if test.any() else None
    return out, overall


# --------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------
def _stored(meta: dict, *keys):
    v = meta.get("metrics") or {}
    for k in keys:
        v = (v or {}).get(k)
    return v


def run(eta_path: Path, risk_path: Path, datasets_dir: Path,
        log: Callable[[str], None] = print) -> dict:
    warnings: list[str] = []
    eta, eta_meta = eta_model.EtaModel.load(eta_path)
    risk, risk_meta = risk_model.RiskModel.load(risk_path)
    eta_df, eta_ds = load_full(eta_meta, datasets_dir, eta_model.load_dataset, ETA_EXTRA)
    risk_df, risk_ds = load_full(risk_meta, datasets_dir, risk_model.load_dataset, ())
    log(f"ETA model {eta_meta.get('model_version')}: {len(eta_df):,} samples of {eta_ds.name}")
    log(f"Risk model {risk_meta.get('model_version')}: {len(risk_df):,} reports of {risk_ds.name}")

    if (eta_meta.get("history_file"), eta_meta.get("split_at")) != (risk_meta.get("history_file"),
                                                                    risk_meta.get("split_at")):
        warnings.append("Os modelos de ETA e de risco vêm de exportações diferentes "
                        f"({eta_meta.get('history_file')}, {risk_meta.get('history_file')}).")
    if eta_meta.get("features_version") != features.FEATURES_VERSION:
        warnings.append(f"Dataset com features {eta_meta.get('features_version')}; "
                        f"este código é {features.FEATURES_VERSION}.")
    if eta_meta.get("medians") != "leave-one-day-out":
        warnings.append(f"Medianas {eta_meta.get('medians') or 'sem registo (anterior à t11.2)'}: nos dias "
                        "de treino, as medianas incluem o próprio dia, e o erro das regras parece menor "
                        "do que no teste.")

    started = time.monotonic()
    eta_by_day, eta_mae = eta_days(eta_df, eta)
    risk_by_day, risk_ll = risk_days(risk_df, risk)
    stored = _stored(eta_meta, "test", "overall", "model", "mae")
    if stored is None or eta_mae is None or abs(stored - eta_mae) > 1e-6:
        warnings.append(f"MAE de teste do modelo de ETA recalculado {eta_mae}; o JSON do modelo diz "
                        f"{stored}: código, features ou bibliotecas mudaram.")
    stored = _stored(risk_meta, "test", "overall", "log_loss")
    if stored is None or risk_ll is None or abs(stored - risk_ll) > 1e-9:
        warnings.append(f"Perda logarítmica de teste do modelo de risco recalculada {risk_ll}; "
                        f"o JSON do modelo diz {stored}.")

    days = []
    for d, s in sorted(set(eta_by_day) | set(risk_by_day), key=lambda k: (k[0], k[1] != "train", k[1])):
        x = date.fromordinal(d)
        days.append({"day": x.isoformat(), "weekday": WEEKDAYS_PT[x.weekday()], "split": s,
                     "eta": eta_by_day.get((d, s)), "risk": risk_by_day.get((d, s))})
    small = [_row(d) for d in days if (d["eta"] or {}).get("n", 0) < MIN_DAY_SAMPLES]
    if small:
        warnings.append(f"Dias com menos de {_n(MIN_DAY_SAMPLES)} amostras de ETA (valores pouco "
                        f"fiáveis): {', '.join(small)}.")

    eta_train, eta_test = (eta_df[eta_df["split"] == s] for s in ("train", "test"))
    risk_train, risk_test = (risk_df[risk_df["split"] == s] for s in ("train", "test"))
    result_shift = {
        "labels": {**shift(eta_train, eta_test, ("eta_s",)),
                   **shift(risk_train, risk_test, ("future_delay_s", "delay_event"))},
        "eta_features": shift(eta_train, eta_test, eta_model.NUMERIC_FEATURES,
                              eta_model.CATEGORICAL_FEATURES),
        "risk_features": shift(risk_train, risk_test, risk_model.NUMERIC_FEATURES,
                               risk_model.CATEGORICAL_FEATURES),
    }
    log(f"Drift measured in {time.monotonic() - started:.1f} s")

    return {
        "drift_version": DRIFT_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "inputs": {
            "eta_model": eta_meta.get("model_version"), "eta_dataset": eta_ds.name,
            "risk_model": risk_meta.get("model_version"), "risk_dataset": risk_ds.name,
            "history_file": eta_meta.get("history_file"), "split_at": eta_meta.get("split_at"),
            "data_from": eta_meta.get("data_from"), "data_to": eta_meta.get("data_to"),
            "features_version": eta_meta.get("features_version"), "medians": eta_meta.get("medians"),
            "risk_version": risk_meta.get("risk_version"),
            "eta_samples": {"train": len(eta_train), "test": len(eta_test)},
            "risk_reports": {"train": len(risk_train), "test": len(risk_test)},
        },
        "parameters": {"service_day_start_h": features.SERVICE_DAY_START_H, "psi_bins": PSI_BINS,
                       "psi_floor": PSI_FLOOR, "min_day_samples": MIN_DAY_SAMPLES,
                       "countdown_max_age_s": eta_model.COUNTDOWN_MAX_AGE_S},
        "warnings": warnings, "days": days, "shift": result_shift,
        "versions": {"python": platform.python_version(), "scikit-learn": sklearn.__version__,
                     "numpy": np.__version__, "pandas": pd.__version__},
    }


# --------------------------------------------------------------------------
# Report (Portuguese, like docs/; number and table helpers in report_md.py)
# --------------------------------------------------------------------------
def _day(d: dict) -> str:
    return f"{d['day']} ({d['weekday']})"


def _part(d: dict) -> str:
    return SPLIT_PT.get(d["split"], d["split"])


def _row(d: dict) -> str:
    return f"{d['day']} ({d['weekday']}, {_part(d)})"


def _list(names: list[str]) -> str:
    return ", ".join(f"`{c}`" for c in names) if names else "nenhuma"


def summary_lines(r: dict) -> list[str]:
    out, min_n = [], r["parameters"]["min_day_samples"]
    full = [(d["eta"]["baseline_ahead"]["mae"], _row(d)) for d in r["days"]
            if d["eta"] and d["eta"]["n"] >= min_n and d["eta"]["baseline_ahead"]["mae"] is not None]
    if full:
        lo, hi = min(full), max(full)
        out.append(f"- **Medianas + à frente, por dia** (linhas da §1 com pelo menos {_n(min_n)} "
                   f"amostras): MAE de {_n(lo[0])} s, {lo[1]}, a {_n(hi[0])} s, {hi[1]}.")
    for name, key in (("ETA", "eta_features"), ("risco", "risk_features")):
        block = r["shift"][key]
        sig = [c for c, v in block.items() if psi_level(v["psi"]) == "significativa"]
        mod = [c for c, v in block.items() if psi_level(v["psi"]) == "moderada"]
        out.append(f"- **Features do modelo de {name}, treino → teste:** mudança significativa "
                   f"(PSI ≥ 0,25) em {_list(sig)}; moderada (0,10–0,25) em {_list(mod)}.")
    lab = r["shift"]["labels"]
    ev, fd, eta = lab["delay_event"], lab["future_delay_s"], lab["eta_s"]
    out.append(f"- **Rótulos, treino → teste:** eventos de atraso {_pct(ev['train']['mean'], 1)} → "
               f"{_pct(ev['test']['mean'], 1)}; `future_delay_s` mediano {_n(fd['train']['median'])} s → "
               f"{_n(fd['test']['median'])} s; `eta_s` mediano {_n(eta['train']['median'])} s → "
               f"{_n(eta['test']['median'])} s.")
    return out


def _shift_rows(block: dict, nd: int = 1) -> list[list[str]]:
    """One row per feature; the binary day_type shows its mean (the weekend share), not
    its median."""
    rows = []
    for c, v in block.items():
        tr, te = v["train"], v["test"]
        if c in MEAN_COLUMNS:
            centre = [f"{_n(x.get('mean'), 2)} (média)" for x in (tr, te)]
        else:
            centre = [_n(x.get("median"), nd) for x in (tr, te)]
        rows.append([f"`{c}`", *centre, _pct(tr["missing"], 1), _pct(te["missing"], 1),
                     _n(v["psi"], 3), psi_level(v["psi"])])
    return rows


def report_markdown(r: dict) -> str:
    i, p = r["inputs"], r["parameters"]
    out = [f"# Drift dos dados e dos erros (T22) — {r['created_at'][:16].replace('T', ' ')} UTC", "",
           f"Gerado por `Demo/drift.py` {r['drift_version']} (`docs/relatorio_ml.md` §7).", "",
           "## Entradas", "",
           f"- **Modelos de avaliação:** ETA `{i['eta_model']}`, risco `{i['risk_model']}`.",
           f"- **Datasets:** `{i['eta_dataset']}`, `{i['risk_dataset']}` (features {i['features_version']}, "
           f"medianas {i['medians'] or 'sem registo'}, risco {i['risk_version']}).",
           f"- **Dados:** {i['data_from']} a {i['data_to']}; teste a partir de {i['split_at']}. "
           f"ETA: {_n(i['eta_samples']['train'])} amostras de treino e {_n(i['eta_samples']['test'])} de "
           f"teste; risco: {_n(i['risk_reports']['train'])} e {_n(i['risk_reports']['test'])} relatos.",
           f"- **Dia de serviço:** das {p['service_day_start_h']:02d}:00 às {p['service_day_start_h']:02d}:00 "
           "de Londres (`features.service_day`).",
           ""]
    if r["warnings"]:
        out += ["**Avisos:**", "", *[f"- {w}" for w in r["warnings"]], ""]
    out += ["## Em resumo", "", *summary_lines(r), ""]

    out += ["## 1. ETA por dia de serviço", "",
            "Uma linha por dia e parte (um dia cortado pelo início do teste tem duas). Erro absoluto "
            "médio (s) nas amostras da linha. *Modelo*: só nas linhas de teste (nas de treino seria medido "
            "sobre os dados em que foi ajustado). *Countdown*: só as amostras com previsão com até "
            f"{_n(p['countdown_max_age_s'])} s (cobertura ao lado), por isso não é comparável com as outras "
            "colunas. *Viés* das medianas = média de (previsto − observado): negativo = o dia foi mais "
            "lento do que as medianas.", ""]
    out += _table(["Dia", "Parte", "Amostras", "Viagens", "Medianas", "Viés", "Med. + à frente", "Modelo",
                   "Countdown: cobertura", "Countdown"],
                  [[_day(d), _part(d), _n(e["n"]), _n(e["trips"]), _n(e["baseline"]["mae"]),
                    _n(e["baseline"]["bias"]), _n(e["baseline_ahead"]["mae"]), _n(e["model"]["mae"]),
                    _pct(e["countdown"]["coverage"], 1), _n(e["countdown"]["mae"])]
                   for d in r["days"] if (e := d["eta"])], align="ll" + "r" * 8)

    out += ["## 2. Risco por dia de serviço", "",
            "*Eventos*: parte dos relatos com `delay_event` = 1 (atraso próprio > 120 s nos 15 min "
            "seguintes). *Modelo*: só nas linhas de teste; a probabilidade média prevista deve ficar "
            "perto da taxa de eventos da linha.", ""]
    out += _table(["Dia", "Parte", "Relatos", "Eventos", "future_delay_s: mediana", "p90",
                   "Modelo: prob. média", "Perda log.", "ROC AUC"],
                  [[_day(d), _part(d), _n(k["n"]), _pct(k["event_rate"], 1), _n(k["future_delay_median_s"]),
                    _n(k["future_delay_p90_s"]), _pct(k["model"]["mean_p"], 1), _n(k["model"]["log_loss"], 3),
                    _n(k["model"]["roc_auc"], 3)]
                   for d in r["days"] if (k := d["risk"])], align="ll" + "r" * 7)

    lines = eta_model.line_order(np.array([ln for d in r["days"] for blk in (d["eta"], d["risk"]) if blk
                                           for ln in blk["by_line"]], dtype=object))
    out += ["## 3. Por linha e dia de serviço", "",
            "Taxa de eventos de atraso e MAE (s) das medianas + à frente, por linha.", ""]
    out += _table(["Dia", "Parte", *[f"Eventos {ln}" for ln in lines],
                   *[f"Med. + à frente {ln}" for ln in lines]],
                  [[_day(d), _part(d),
                    *[_pct(((d["risk"] or {}).get("by_line", {}).get(ln) or {}).get("event_rate"), 1) for ln in lines],
                    *[_n(((d["eta"] or {}).get("by_line", {}).get(ln) or {}).get("baseline_ahead_mae")) for ln in lines]]
                   for d in r["days"]], align="ll" + "r" * (2 * len(lines)))

    out += ["## 4. Treino → teste", "",
            "PSI (índice de estabilidade da população) dos valores de teste em relação aos de treino: "
            f"{p['psi_bins']} intervalos pelos quantis do treino, mais um abaixo do mínimo e outro acima "
            "do máximo do treino, e um para os valores em falta. Leitura habitual: < 0,10 estável, "
            "0,10–0,25 moderada, ≥ 0,25 significativa. Uma mudança entre treino e teste não é por si um "
            "erro (o teste pode ser outro tipo de dia); mostra onde o modelo trabalha fora do que viu.", "",
            "### 4.1 Rótulos", ""]
    labels = r["shift"]["labels"]
    out += _table(["Rótulo", "Média treino", "Média teste", "Mediana treino", "Mediana teste", "PSI", "Leitura"],
                  [[f"`{c}`", _n(v["train"]["mean"], 3 if c == "delay_event" else 1),
                    _n(v["test"]["mean"], 3 if c == "delay_event" else 1), _n(v["train"]["median"]),
                    _n(v["test"]["median"]), _n(v["psi"], 3), psi_level(v["psi"])]
                   for c, v in labels.items()], align="lrrrrrl")
    header = ["Feature", "Mediana treino", "Mediana teste", "Em falta treino", "Em falta teste", "PSI", "Leitura"]
    out += ["### 4.2 Features do modelo de ETA", "",
            "Uma amostra por relato e paragem à frente.", ""]
    out += _table(header, _shift_rows(r["shift"]["eta_features"]), align="lrrrrrl")
    out += ["### 4.3 Features do modelo de risco", "", "Uma amostra por relato.", ""]
    out += _table(header, _shift_rows(r["shift"]["risk_features"]), align="lrrrrrl")

    v = r["versions"]
    out += ["## Versões", "",
            f"Python {v['python']}, scikit-learn {v['scikit-learn']}, numpy {v['numpy']}, pandas {v['pandas']}.", ""]
    return "\n".join(out)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--eta-model", type=Path, help="evaluation eta_<stamp>.json (default: newest)")
    parser.add_argument("--risk-model", type=Path, help="evaluation risk_<stamp>.json (default: newest)")
    parser.add_argument("--models-dir", type=Path, default=DATA_DIR / "models")
    parser.add_argument("--datasets-dir", type=Path, default=DATA_DIR / "datasets")
    parser.add_argument("--out-dir", type=Path, default=DATA_DIR / "reports")
    parser.add_argument("--no-save", action="store_true", help="print the report only")
    args = parser.parse_args(argv)

    started = time.monotonic()
    result = run(backtest.resolve_model(args.eta_model, args.models_dir, "eta"),
                 backtest.resolve_model(args.risk_model, args.models_dir, "risk"), args.datasets_dir)
    markdown = report_markdown(result)
    print(markdown)
    if not args.no_save:
        md_path, json_path = _save(result, markdown, args.out_dir, "drift")
        print(f"Wrote {md_path} and {json_path.name}")
    print(f"Done in {time.monotonic() - started:.1f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
