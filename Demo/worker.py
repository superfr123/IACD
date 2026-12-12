r"""
worker.py — Live inference worker: GPS reports → ETA and delay risk → API (task T17).

Runs next to the collector on the same database and never blocks it (short read and
write transactions, as features.py). Every cycle (WORKER_INTERVAL_S, default 10 s):

  1. matcher.run_historical matches the reports of the last TRIP_WINDOW_S (only the new
     ones: the rest are already in vehicle_matches).
  2. arrivals.load_trips / trip_events and features.build_index rebuild the trips of that
     window, with the medians of the models' history_<stamp>.json: the same code that
     built the training data, so the features are computed the same way.
  3. For each trip, its last report is predicted once, if it is fresh
     (now − recorded_at ≤ LIVE_MAX_STALENESS_S): ETA for every stop ahead whose median
     travel time is within the ETA model's horizon (30 min), and one delay risk.
  4. All predictions of the cycle go to POST /predictions/batch (header X-API-Key).
  5. WORKER_STATUS_PATH is rewritten (Docker health check, latency for T20).

Models: the newest *deployment* eta_<stamp> and risk_<stamp> pair in the models folder
that share one history_<stamp>.json (looked up in the models folder, then datasets/).
The folder is checked every MODEL_CHECK_S, so newer models are picked up without a
restart; if they fail to load, the worker keeps the ones it has.

A failed cycle (database busy, API down, unexpected error) is logged and the next cycle
runs as usual; the batch of a failed post is dropped (predictions are only useful fresh).

Run:
    python Demo/worker.py --once --dry-run        # one cycle, print instead of posting
    python Demo/worker.py --api-url http://127.0.0.1:8000
In Docker Compose: service "worker" (docker-compose.yml), models copied into
/data/models with docker compose cp (docs/servico_inferencia.md).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
import time
import traceback
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import pandas as pd
import requests

try:
    import arrivals
    import eta_model
    import features
    import matcher
    import risk_model
    import storage
    from contract import (DATA_DIR, DB_PATH, DELAY_EVENT_HORIZON_MIN, LIVE_MAX_STALENESS_S,
                          parse_utc)
    from healthcheck import WORKER_STATUS_PATH
except ModuleNotFoundError:  # imported as Demo.worker from the repository root
    from Demo import arrivals, eta_model, features, matcher, risk_model, storage
    from Demo.contract import (DATA_DIR, DB_PATH, DELAY_EVENT_HORIZON_MIN,
                               LIVE_MAX_STALENESS_S, parse_utc)
    from Demo.healthcheck import WORKER_STATUS_PATH

WORKER_VERSION = "t17.1"

INTERVAL_S = 10.0              # fetch → prediction must stay well under 30 s (T20)
TRIP_WINDOW_S = 3 * 3600.0     # longer than any trip: whole trips, headways, ahead delays
HORIZON_S = features.HORIZON_MIN * 60.0   # the ETA model's training horizon
MAX_REPORT_AGE_S = LIVE_MAX_STALENESS_S   # older reports are not predicted (contract §4)
MODEL_CHECK_S = 60.0
TOPOLOGY_RELOAD_S = 600.0
POST_TIMEOUT_S = 10.0
BATCH_MAX = 5000               # PredictionBatch limit in Api_service/app/schemas.py
EXPLAIN_FEATURES = ("avg_speed_kmh", "segment_delay_s", "headway_ratio")   # schemas.Features


def _utc_now() -> float:
    return time.time()


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


def _since(t: float) -> str:
    """Lower bound in the text format of recorded_at (YYYY-MM-DDTHH:MM:SS+00:00)."""
    return _iso(t)


def _num(v) -> Optional[float]:
    """JSON-safe number: NaN and None become None."""
    if v is None:
        return None
    v = float(v)
    return None if math.isnan(v) else round(v, 3)


def _log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} {msg}", flush=True)


# --------------------------------------------------------------------------
# Models
# --------------------------------------------------------------------------
@dataclass
class Models:
    eta: eta_model.EtaModel
    risk: risk_model.RiskModel
    history: features.History
    eta_meta: dict
    risk_meta: dict
    key: tuple                     # (eta .json, risk .json, history .json) file names

    @property
    def version(self) -> str:
        """What the API stores in model_version: both models of the prediction."""
        return f"{self.eta_meta.get('model_version')}+{self.risk_meta.get('model_version')}"


def _deployment_models(models_dir: Path, prefix: str) -> list[tuple[Path, dict]]:
    """(json path, metadata) of the deployment models of one kind, newest first, whose
    .joblib is already there (a copy in progress is skipped)."""
    out = []
    for path in sorted(models_dir.glob(f"{prefix}_*.json"), reverse=True):
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if meta.get("role") == "deployment" and path.with_suffix(".joblib").exists():
            out.append((path, meta))
    return out


def history_path(name: Optional[str], models_dir: Path, datasets_dir: Path) -> Optional[Path]:
    if not name:
        return None
    for d in (models_dir, datasets_dir):
        if (d / name).exists():
            return d / name
    return None


def find_models(models_dir: Path, datasets_dir: Path) -> Optional[tuple[Path, Path, Path]]:
    """Newest deployment ETA model that has a deployment risk model with the same
    history file (and that history file): (eta json, risk json, history json)."""
    risks = _deployment_models(models_dir, "risk")
    for eta_path, eta_meta in _deployment_models(models_dir, "eta"):
        hist_name = eta_meta.get("history_file")
        hist = history_path(hist_name, models_dir, datasets_dir)
        if hist is None:
            continue
        for risk_path, risk_meta in risks:
            if risk_meta.get("history_file") == hist_name:
                return eta_path, risk_path, hist
    return None


def load_models(eta_path: Path, risk_path: Path, hist_path: Path) -> Models:
    eta, eta_meta = eta_model.EtaModel.load(eta_path)
    risk, risk_meta = risk_model.RiskModel.load(risk_path)
    if eta_meta.get("history_file") != risk_meta.get("history_file"):
        raise ValueError(f"{eta_path.name} and {risk_path.name} were trained with different "
                         f"history files ({eta_meta.get('history_file')}, "
                         f"{risk_meta.get('history_file')})")
    history = features.History.from_json(json.loads(hist_path.read_text(encoding="utf-8")))
    return Models(eta, risk, history, eta_meta, risk_meta,
                  (Path(eta_path).with_suffix(".json").name,
                   Path(risk_path).with_suffix(".json").name, hist_path.name))


# --------------------------------------------------------------------------
# One cycle: reports → predictions
# --------------------------------------------------------------------------
@dataclass
class _Report:
    td: features.TripData
    j: int
    rf: features.ReportFeatures
    stops: list[tuple[int, str]]   # (stop index, ATCO code) predicted


def predict_cycle(conn, topology: dict, lines: list[str], models: Models,
                  predicted: dict[int, float], now: float,
                  stats: Counter) -> list[dict]:
    """Prediction items (the API's PredictionIn) for every new fresh report; the reports
    are added to `predicted` (observation_id → recorded_at) so they are not sent again."""
    since = _since(now - TRIP_WINDOW_S)
    matcher.run_historical(conn, topology, lines, since=since)
    trips = [t for t in arrivals.load_trips(conn, topology, lines, stats, since=since) if t.track]
    events = {(t.key, t.vehicle_ref): arrivals.trip_events(t, stats) for t in trips}
    index = features.build_index(trips, events)
    index.attach_history(models.history)
    ctx = features.FeatureContext(index, models.history)
    stats["trips"] += len(index.trips)
    if index.trips:
        stats["newest_report_age_s"] = round(now - max(td.times[-1] for td in index.trips), 1)

    # One bus, one current report: a bus starting a new trip (or whose journey ref
    # changed) also has a recent older trip, whose last report is not its position.
    newest: dict[str, features.TripData] = {}
    for td in index.trips:
        best = newest.get(td.trip.vehicle_ref)
        if best is None or td.times[-1] > best.times[-1]:
            newest[td.trip.vehicle_ref] = td

    reports: list[_Report] = []
    eta_rows, risk_rows = [], []
    for td in index.trips:
        if newest[td.trip.vehicle_ref] is not td:
            continue
        j = len(td.times) - 1
        t, obs = td.times[j], td.obs_ids[j]
        if obs in predicted:
            continue
        if now - t > MAX_REPORT_AGE_S:
            stats["stale"] += 1
            continue
        predicted[obs] = t
        end = features.route_end(td)
        if end is not None and t > end[0]:      # standing at the end of the route (layover)
            stats["after_route_end"] += 1
            continue
        rf = features.report_features(ctx, td, j)
        if rf is None:
            stats["not_between_stops"] += 1
            continue
        # The same guarantee as in training: nothing used is newer than the report.
        assert rf.max_known <= t + 1e-6, (td.trip.key, rf.max_known - t)
        stops = []
        for k in range(rf.next_idx, len(td.pos)):
            target = features.target_features(rf, k)
            if target["hist_travel_s"] > HORIZON_S:
                break
            atco = td.branch.stops[k].atco_code
            if atco:
                stops.append((k, atco))
                eta_rows.append({**rf.values, **target})
        if not stops:
            stats["no_stop_in_horizon"] += 1
            continue
        reports.append(_Report(td, j, rf, stops))
        risk_rows.append(features.risk_features(rf))

    for o in [o for o, rt in predicted.items() if rt < now - TRIP_WINDOW_S]:
        del predicted[o]
    stats["reports"] += len(reports)
    if not reports:
        return []

    eta = models.eta.predict(pd.DataFrame(eta_rows))
    risk = models.risk.predict_proba(pd.DataFrame(risk_rows))
    ids = [r.td.obs_ids[r.j] for r in reports]
    times = {row[0]: (row[1], row[2]) for row in conn.execute(
        f"SELECT id, fetched_at, recorded_at FROM vehicle_observations "
        f"WHERE id IN ({','.join('?' * len(ids))})", ids)}

    items, e = [], 0
    version = models.version
    for r, rep in enumerate(reports):
        obs = rep.td.obs_ids[rep.j]
        fetched_at, recorded_at = times.get(obs, (None, None))
        explain = {k: _num(rep.rf.values.get(k)) for k in EXPLAIN_FEATURES}
        for _, atco in rep.stops:
            items.append({
                "observation_id": str(obs), "vehicle_id": rep.td.trip.vehicle_ref,
                "line": rep.td.line_ref, "direction": rep.td.direction, "stop_id": atco,
                "recorded_at": recorded_at or _iso(rep.td.times[rep.j]), "fetched_at": fetched_at,
                "eta_seconds": round(float(eta[e]), 1), "delay_risk": round(float(risk[r]), 4),
                "horizon_min": DELAY_EVENT_HORIZON_MIN, "model_version": version,
                "features": explain,
            })
            e += 1
    stats["predictions"] += len(items)
    return items


def latency(items: list[dict], at: float) -> dict:
    """Seconds from the first fetch (and from the GPS time) of each report to `at`."""
    fetched, recorded = {}, {}
    for it in items:
        f, r = parse_utc(it.get("fetched_at")), parse_utc(it["recorded_at"])
        if f is not None:
            fetched[it["observation_id"]] = at - f.timestamp()
        if r is not None:
            recorded[it["observation_id"]] = at - r.timestamp()

    def pct(vals):
        if not vals:
            return None
        v = np.fromiter(vals.values(), dtype=np.float64)
        return {"p50": round(float(np.percentile(v, 50)), 1),
                "p95": round(float(np.percentile(v, 95)), 1), "max": round(float(v.max()), 1)}
    return {"from_fetch_s": pct(fetched), "from_gps_s": pct(recorded)}


# --------------------------------------------------------------------------
# Posting
# --------------------------------------------------------------------------
class PostError(Exception):
    pass


def make_poster(api_url: str, api_key: str = "",
                timeout: float = POST_TIMEOUT_S) -> Callable[[list[dict]], dict]:
    """A function that posts prediction items to POST /predictions/batch in chunks of
    at most BATCH_MAX and returns the summed API answers."""
    session = requests.Session()
    url = api_url.rstrip("/") + "/predictions/batch"
    headers = {"X-API-Key": api_key} if api_key else {}

    def post(items: list[dict]) -> dict:
        total = Counter()
        for start in range(0, len(items), BATCH_MAX):
            try:
                resp = session.post(url, json={"predictions": items[start:start + BATCH_MAX]},
                                    headers=headers, timeout=timeout)
            except requests.RequestException as e:
                raise PostError(f"{type(e).__name__}: {e}") from e
            if resp.status_code >= 300:
                raise PostError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            total.update({k: v for k, v in resp.json().items() if isinstance(v, int)})
        return dict(total)
    return post


# --------------------------------------------------------------------------
# The loop
# --------------------------------------------------------------------------
class Worker:
    def __init__(self, db_path: Path, models_dir: Path, datasets_dir: Path,
                 status_path: Path, post: Optional[Callable[[list[dict]], dict]],
                 eta_path: Optional[Path] = None, risk_path: Optional[Path] = None,
                 clock: Callable[[], float] = _utc_now, log: Callable[[str], None] = _log,
                 postgres: bool = False):
        self.db_path, self.models_dir, self.datasets_dir = Path(db_path), Path(models_dir), Path(datasets_dir)
        self.status_path = Path(status_path)
        self.post = post                      # None: dry run (print, don't post)
        self.fixed = (Path(eta_path), Path(risk_path)) if eta_path and risk_path else None
        self.clock, self.log = clock, log
        self.conn = None
        self.postgres = postgres
        self.topology: dict = {}
        self.lines: list[str] = []
        self.topology_at = -math.inf
        self.models: Optional[Models] = None
        self.models_checked_at = -math.inf
        self.waiting_logged_at = -math.inf
        self.failed_key: Optional[tuple] = None
        self.predicted: dict[int, float] = {}
        self.cycles = 0
        self.status: dict = {"worker_version": WORKER_VERSION, "state": "starting",
                             "models": None, "last_cycle_at": None, "post_ok": None}

    # -- setup -------------------------------------------------------------
    def _connect(self) -> None:
        if self.conn is None:
            if self.postgres:
                self.conn = storage.connect_postgres()
                return
            if not self.db_path.exists():
                raise FileNotFoundError(f"database not found: {self.db_path}")
            self.conn = sqlite3.connect(str(self.db_path), timeout=matcher.SQLITE_TIMEOUT_S)
            self.conn.row_factory = sqlite3.Row

    def _topology(self, now: float) -> None:
        if now - self.topology_at >= TOPOLOGY_RELOAD_S or not self.topology:
            self.topology = matcher.load_topology_from_db(self.conn)
            self.lines = sorted(self.topology, key=matcher._line_key)
            self.topology_at = now

    def _models(self, now: float) -> None:
        if now - self.models_checked_at < MODEL_CHECK_S and self.models is not None:
            return
        self.models_checked_at = now
        if self.fixed:
            eta_path, risk_path = self.fixed
            meta = json.loads(eta_path.with_suffix(".json").read_text(encoding="utf-8"))
            hist = history_path(meta.get("history_file"), eta_path.parent, self.datasets_dir)
            found = (eta_path, risk_path, hist) if hist else None
        else:
            found = find_models(self.models_dir, self.datasets_dir)
        if found is None:
            if self.models is None and now - self.waiting_logged_at >= MODEL_CHECK_S:
                self.waiting_logged_at = now
                self.log(f"waiting for models: no deployment eta_/risk_ pair with its history "
                         f"file in {self.models_dir}")
            return
        key = tuple(Path(p).with_suffix(".json").name for p in found)
        if self.models is not None and key == self.models.key:
            return
        if key == self.failed_key:
            return
        try:
            models = load_models(*found)
        except Exception as e:  # keep the current models (e.g. a copy in progress)
            self.failed_key = key
            self.log(f"could not load {key[0]} + {key[1]}: {type(e).__name__}: {e}")
            return
        old = self.models.version if self.models else None
        self.models, self.failed_key = models, None
        self.log(f"models {'switched to' if old else 'loaded:'} {models.version} "
                 f"(history {models.key[2]})" + (f", was {old}" if old else ""))

    # -- one cycle ---------------------------------------------------------
    def step(self) -> dict:
        started = self.clock()
        self.cycles += 1
        stats: Counter = Counter()
        st = self.status
        st.update({"error": None})
        try:
            self._connect()
            self._topology(started)
            self._models(started)
            st["models"] = self.models.version if self.models else None
            if not self.topology:
                st["state"] = "waiting_for_topology"
            elif self.models is None:
                st["state"] = "waiting_for_models"
            else:
                items = predict_cycle(self.conn, self.topology, self.lines, self.models,
                                      self.predicted, started, stats)
                if self.postgres:
                    self.conn.commit()  # do not hold a DB transaction during the HTTP post
                self._deliver(items, stats)
            if self.postgres:
                self.conn.commit()
        except storage.db_errors() as e:
            st.update({"state": "db_error", "error": f"{type(e).__name__}: {e}"})
            self.close()                          # reconnect on the next cycle
        except FileNotFoundError as e:
            st.update({"state": "db_error", "error": str(e)})
        except Exception as e:  # never let one cycle stop the worker
            st.update({"state": "error", "error": f"{type(e).__name__}: {e}"})
            self.log(traceback.format_exc().rstrip())
            if self.postgres:
                self.close()
        ended = self.clock()
        st.update({"last_cycle_at": _iso(ended), "cycle_s": round(ended - started, 2),
                   "cycles": self.cycles, "trips": stats["trips"], "reports": stats["reports"],
                   "stale_reports": stats["stale"],
                   "newest_report_age_s": stats.get("newest_report_age_s")})
        if st["error"]:
            st.update({"last_error": st["error"], "last_error_at": _iso(ended)})
        self._write_status()
        self.log(self._line())
        return dict(st)

    def _deliver(self, items: list[dict], stats: Counter) -> None:
        st = self.status
        st.update({"state": "running", "predictions": len(items), "posted": 0})
        if not items:
            st.update({"post_ok": None, "latency": None})
            return
        if self.post is None:                      # dry run
            st.update({"post_ok": None, "latency": latency(items, self.clock())})
            for line in dry_run_lines(items):
                self.log(line)
            return
        try:
            answer = self.post(items)
        except PostError as e:
            st.update({"state": "api_error", "post_ok": False, "error": str(e), "latency": None})
            return
        st.update({"post_ok": True, "posted": len(items), "alerts": answer,
                   "latency": latency(items, self.clock())})

    def _line(self) -> str:
        st = self.status
        head = f"cycle {self.cycles} {st['state']} {st.get('cycle_s', 0):.1f} s"
        if st["state"] in ("running", "api_error"):
            lat = (st.get("latency") or {}).get("from_fetch_s")
            alerts = st.get("alerts") or {}
            head += (f": {st['reports']} new reports of {st['trips']} trips, "
                     f"{st.get('predictions', 0)} predictions")
            if st.get("post_ok"):
                head += f" posted (alerts: {alerts.get('high', 0)} high, {alerts.get('medium', 0)} medium)"
            if lat:
                head += f"; fetch → post p50 {lat['p50']:.0f} s, p95 {lat['p95']:.0f} s"
        if st["error"]:
            head += f" | {st['error']}"
        return head

    def _write_status(self) -> None:
        self.status_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.status_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.status, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.status_path)

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def run(self, interval: float = INTERVAL_S, once: bool = False,
            sleep: Callable[[float], None] = time.sleep) -> None:
        try:
            while True:
                started = self.clock()
                self.step()
                if once:
                    break
                sleep(max(0.0, started + interval - self.clock()))
        except KeyboardInterrupt:
            self.log("stopped")
            self.status["state"] = "stopped"
            self._write_status()
        finally:
            self.close()


def dry_run_lines(items: list[dict], limit: int = 12) -> list[str]:
    """One line per report: bus, risk and the first / last stop predicted."""
    by_obs: dict[str, list[dict]] = {}
    for it in items:
        by_obs.setdefault(it["observation_id"], []).append(it)
    out = []
    for obs, its in list(by_obs.items())[:limit]:
        a, b = its[0], its[-1]
        out.append(f"  line {a['line']:>4s} {a['vehicle_id']:9s} risk {a['delay_risk']:.2f}  "
                   f"{len(its):2d} stops: {a['stop_id']} in {a['eta_seconds'] / 60:.1f} min "
                   f"… {b['stop_id']} in {b['eta_seconds'] / 60:.1f} min")
    if len(by_obs) > limit:
        out.append(f"  … and {len(by_obs) - limit} more reports")
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--api-url", default=os.getenv("API_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--interval", type=float,
                        default=float(os.getenv("WORKER_INTERVAL_S") or INTERVAL_S))
    parser.add_argument("--models-dir", type=Path, default=DATA_DIR / "models")
    parser.add_argument("--eta-model", type=Path, help="this ETA model (.json) instead of the newest pair")
    parser.add_argument("--risk-model", type=Path, help="this risk model (.json); with --eta-model")
    parser.add_argument("--status", type=Path, default=WORKER_STATUS_PATH)
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--dry-run", action="store_true", help="print the predictions, don't post")
    args = parser.parse_args(argv)
    if bool(args.eta_model) != bool(args.risk_model):
        parser.error("--eta-model and --risk-model go together")

    try:   # where `docker compose cp` puts the models (it needs the folder to exist)
        args.models_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    post = None if args.dry_run else make_poster(args.api_url, os.getenv("INTERNAL_API_KEY", ""))
    postgres = args.db is None and storage.postgres_enabled()
    _log(f"worker {WORKER_VERSION}: database {'PostgreSQL' if postgres else args.db or DB_PATH}, models {args.models_dir}, "
         f"every {args.interval:g} s, " + ("dry run" if args.dry_run else f"posting to {args.api_url}"))
    worker = Worker(args.db or DB_PATH, args.models_dir, DATA_DIR / "datasets", args.status, post,
                    args.eta_model, args.risk_model, postgres=postgres)
    worker.run(args.interval, once=args.once)
    return 0


if __name__ == "__main__":
    sys.exit(main())
