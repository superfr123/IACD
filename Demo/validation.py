r"""
validation.py — End-to-end latency, freshness, quotas, secrets and settings of the running stack (task T20).

Read-only: it measures the live Docker Compose stack (project "iacd") and changes nothing.
The fault tests are in resilience.py, on a throwaway stack. Docs: docs/validacao.md.

  1. Latency (NFR-01: ≤ 30 s for 95% of the runs). One run = one GPS report predicted.
     The clock starts when the collector began the BODS request that brought the report
     (fetched_at) and stops when the API stored the prediction (predicted_at), read from
     the API's predictions.db over the last --hours (the API keeps 24 h). Also from the
     bus's own GPS time, by line and by hour, and the episodes over 30 s with their
     likely cause (a worker or API start, from the container logs).
  2. Freshness: how often each bus's prediction is renewed, and a live check of the API
     (--probe-s): age of the predictions it serves, and the share of live buses with one.
  3. Quotas (CON-01): BODS requests of the host collector and of the Compose collector
     (one key), against the BODS consumer limit (one request per 5 s); TfL requests
     against its limits; HTTP errors in the Compose collector's log.
  4. Secrets: .env not in Git, .env.example empty, the BODS key in no tracked file, and
     in how many commits of the history; key-like values in tracked files. Nothing
     secret is printed or saved: only counts and masked values.
  5. Settings (NFR-02): the runtime settings of each service, from docker compose config
     (secret values replaced by "definida" / "vazia").
  6. Logs: start, warning and error lines of each service in the window, in a
     validation_<stamp>_logs.txt next to the report.

The stack's database is read inside its containers (docker compose exec ... python -,
read-only PostgreSQL or SQLite according to the runtime backend); local snapshots remain SQLite.

Run (host, Docker running):
    $env:IACD_DATA_DIR = "C:\IACD_data"     # the host collector's database, for the quotas
    python Demo/validation.py --no-save      # print the report
    python Demo/validation.py --out-dir reports
Options: --project, --hours, --probe-s, --api-url, --predictions-db FILE (a local copy
instead of the container), --host-db, --repo.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

import numpy as np
import pandas as pd

try:
    import coverage
    from contract import DATA_DIR, DB_PATH, LIVE_MAX_STALENESS_S
    from report_md import num, pct, save, table
except ModuleNotFoundError:  # imported as Demo.validation from the repository root
    from Demo import coverage
    from Demo.contract import DATA_DIR, DB_PATH, LIVE_MAX_STALENESS_S
    from Demo.report_md import num, pct, save, table

VALIDATION_VERSION = "t20.2"
REPO_ROOT = Path(__file__).resolve().parents[1]
LONDON = "Europe/London"

TARGET_S = 30.0                    # NFR-01
EPISODE_MERGE_S = 300.0            # slow cycles closer than this are one episode
CAUSE_WINDOW_S = 300.0             # a start this long before an episode explains it
UPDATE_GAP_MAX_S = LIVE_MAX_STALENESS_S   # longer gaps between a bus's predictions = a break
PROBE_S = 120.0
PROBE_EVERY_S = 10.0
LOG_LINES_PER_SERVICE = 300
LOG_TAIL = 20
SECRET_NAMES = ("BODS_API_KEY", "INTERNAL_API_KEY", "OPENWEATHER_API_KEY", "POSTGRES_PASSWORD")
SCAN_MAX_BYTES = 50 << 20

# Published limits (checked 08/12/2026; docs/validacao.md §4).
BODS_MIN_GAP_S = 5.0
LIMITS = {
    "bods": ("BODS: no máximo um pedido a cada 5 s por consumidor (GOV.UK, «Technical guidance: "
             "SIRI-VM», secção «Consumer rate limit»)"),
    "tfl": ("TfL Unified API: 500 pedidos/min com chave (FAQ do portal da API); 50 pedidos/min "
            "sem chave (fórum técnico da TfL). Os coletores usam a API sem chave"),
}
TFL_ANON_PER_MIN = 50.0
COUNTDOWN_SCHEDULE_PER_MIN = 2.0   # one call for the three lines every 30 s (countdown.py)
TOPOLOGY_CALLS_PER_START = 6       # 3 lines × 2 directions (collector.bootstrap_topology)

PRED_SQL = ("SELECT observation_id, vehicle_id, line, predicted_at, MIN(fetched_at), "
            "MIN(recorded_at), COUNT(*) FROM predictions WHERE is_mock = 0 AND predicted_at >= ? "
            "GROUP BY predicted_at, observation_id, vehicle_id, line")
PRED_COLUMNS = ["observation_id", "vehicle_id", "line", "predicted_at", "fetched_at",
                "recorded_at", "n"]
FETCH_SQL = "SELECT fetched_at FROM raw_payloads WHERE source = ? AND fetched_at >= ?"
SOURCES_SQL = ("SELECT source, COUNT(*) FROM raw_payloads WHERE fetched_at >= ? "
               "GROUP BY source ORDER BY source")

# Log lines kept in the logs file: starts, warnings and errors.
LOG_KEEP = re.compile(r"error|exception|traceback|warn|fail|timed? ?out|locked|refused|"
                      r"unreachable|\b429\b|startup complete|worker t\d+\.\d+:|continuous polling|"
                      r"interrupted|stopped|bootstrap complete|models (loaded|switched)", re.I)
STARTS = {"worker": re.compile(r"worker t\d+\.\d+: database"),
          "api": re.compile(r"Application startup complete"),
          "collector": re.compile(r"Continuous polling every")}
COLLECTOR_ERRORS = {
    "bods_http": re.compile(r"BODS HTTP (\d+)"),
    "bods_network": re.compile(r"BODS network error"),
    "malformed": re.compile(r"Malformed SIRI-VM"),
    "poll_failed": re.compile(r"poll cycle failed"),
    "tfl": re.compile(r"TfL (HTTP|network error)"),
}
KEYLIKE = re.compile(r"(?i)\b(api[_-]?key|token|secret|password)\b[\"']?\s*[:=]\s*[\"']?"
                     r"([A-Za-z0-9_\-]{16,})")


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# Docker Compose
# --------------------------------------------------------------------------
class ComposeError(RuntimeError):
    pass


class Compose:
    """docker compose -p <project> ..., run from the repository root (docker-compose.yml, .env)."""

    def __init__(self, project: str = "iacd", env: Optional[dict] = None, root: Path = REPO_ROOT,
                 runner: Callable = subprocess.run):
        self.project, self.root, self.runner = project, Path(root), runner
        self.env = {**os.environ, **(env or {})}

    def run(self, *args: str, input: Optional[str] = None, check: bool = True,
            timeout: float = 180, compose: bool = True) -> subprocess.CompletedProcess:
        cmd = (["docker", "compose", "-p", self.project, *args] if compose else ["docker", *args])
        try:
            res = self.runner(cmd, cwd=str(self.root), env=self.env, input=input, text=True,
                              encoding="utf-8", errors="replace", capture_output=True,
                              timeout=timeout)
        except subprocess.TimeoutExpired as e:
            raise ComposeError(f"{' '.join(cmd[:6])}: no answer in {timeout:g} s") from e
        except FileNotFoundError as e:
            raise ComposeError("docker not found (is Docker Desktop installed and running?)") from e
        if check and res.returncode != 0:
            raise ComposeError(f"{' '.join(cmd[:8])}: {(res.stderr or res.stdout).strip()[:400]}")
        return res

    def python(self, service: str, code: str, timeout: float = 180):
        """Run Python code (sent on stdin) in a running service; its last stdout line is JSON."""
        out = self.run("exec", "-T", service, "python", "-", input=code, timeout=timeout).stdout
        lines = [l for l in out.strip().splitlines() if l.strip()]
        if not lines:
            raise ComposeError(f"no output from python in {service}")
        return json.loads(lines[-1])

    def sql(self, service: str, db: str, queries: dict, timeout: float = 180) -> dict:
        """Read-only queries on the service's configured backend (see REMOTE_SQL)."""
        return self.python(service, remote_sql_code(db, queries), timeout=timeout)

    def read_text(self, service: str, path: str) -> str:
        return self.run("exec", "-T", service, "cat", path).stdout

    def logs(self, service: str, since: Optional[str] = None) -> str:
        args = ["logs", "--timestamps", "--no-color", "--no-log-prefix"]
        if since:
            args += ["--since", since]
        return self.run(*args, service, check=False, timeout=300).stdout

    def config(self) -> dict:
        return json.loads(self.run("config", "--format", "json").stdout)

    def ps(self) -> list[dict]:
        return parse_ps(self.run("ps", "-a", "--format", "json").stdout)


def parse_ps(out: str) -> list[dict]:
    """docker compose ps --format json: one JSON object per line (newer) or one array."""
    out = out.strip()
    if not out:
        return []
    if out.startswith("["):
        return json.loads(out)
    return [json.loads(l) for l in out.splitlines() if l.strip()]


REMOTE_SQL = """
import json, os, sqlite3
p = json.loads(__PAYLOAD__)
out = {}
c = None
try:
    if os.getenv("IACD_DB_BACKEND") == "postgres":
        try:
            import storage
        except ModuleNotFoundError:
            from Demo import storage
        c = storage.connect_postgres(readonly=True)
    else:
        c = sqlite3.connect("file:" + p["db"] + "?mode=ro", uri=True, timeout=10)
    for name, (sql, params) in p["queries"].items():
        try:
            out[name] = [list(r) for r in c.execute(sql, params)]
        except Exception as e:
            out[name] = {"error": str(e)}
        finally:
            c.rollback()  # PostgreSQL requires this after a failed statement
except Exception as e:
    out = {name: {"error": str(e)} for name in p["queries"]}
finally:
    if c is not None:
        c.close()
print(json.dumps(out))
"""


def remote_sql_code(db: str, queries: dict) -> str:
    """Python code that runs `queries` ({name: (sql, params)}) read-only on `db` and prints
    {name: rows | {"error": ...}} as JSON. Used inside containers and, via local_sql, here."""
    return REMOTE_SQL.replace("__PAYLOAD__", repr(json.dumps({"db": db, "queries": queries})))


def local_sql(db: Path, queries: dict) -> dict:
    """The same queries on a local file, read-only."""
    out = {}
    conn = sqlite3.connect(f"file:{Path(db).as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        for name, (sql, params) in queries.items():
            try:
                out[name] = [list(r) for r in conn.execute(sql, params)]
            except sqlite3.Error as e:
                out[name] = {"error": str(e)}
    finally:
        conn.close()
    return out


def _rows(result, name: str) -> list:
    rows = result.get(name)
    if isinstance(rows, dict):
        raise RuntimeError(f"{name}: {rows.get('error')}")
    return rows or []


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def to_epoch(values) -> np.ndarray:
    """ISO 8601 texts (…Z or …+00:00, with or without fractions) → epoch seconds; NaN if missing."""
    s = pd.Series(list(values), dtype="object")
    if not len(s):
        return np.array([], dtype=np.float64)
    ts = pd.to_datetime(s, utc=True, format="ISO8601", errors="coerce")
    return (ts - pd.Timestamp("1970-01-01", tz="UTC")).dt.total_seconds().to_numpy(dtype=np.float64)


def iso(t: Optional[float]) -> Optional[str]:
    if t is None or not np.isfinite(t):
        return None
    return datetime.fromtimestamp(float(t), timezone.utc).isoformat(timespec="seconds")


def quant(values, target: Optional[float] = None) -> dict:
    """n, p50, p95, p99, max (and the share ≤ target) of the finite values."""
    v = np.asarray(values, dtype=np.float64)
    v = v[np.isfinite(v)]
    if not len(v):
        return {"n": 0}
    out = {"n": int(len(v)), "p50": float(np.percentile(v, 50)),
           "p95": float(np.percentile(v, 95)), "p99": float(np.percentile(v, 99)),
           "max": float(v.max())}
    if target is not None:
        out["share_le_target"] = float((v <= target).mean())
        out["over_target"] = int((v > target).sum())
    return out


def _line_key(line) -> tuple:
    s = str(line)
    return (0, int(s), s) if s.isdigit() else (1, 0, s)


def docker_ts(token: str) -> Optional[float]:
    """Docker log timestamp (2026-12-07T22:38:01.123456789Z) → epoch seconds."""
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)?$", token.strip())
    if not m:
        return None
    frac = (m.group(2) or "")[:7]
    tz = "+00:00" if m.group(3) in (None, "Z") else m.group(3)
    try:
        return datetime.fromisoformat(m.group(1) + frac + tz).timestamp()
    except ValueError:
        return None


def log_lines(text: str) -> list[tuple[Optional[float], str]]:
    """(time, message) for each line of `docker compose logs --timestamps --no-log-prefix`."""
    out = []
    for line in text.splitlines():
        token, _, rest = line.partition(" ")
        t = docker_ts(token)
        out.append((t, rest if t is not None else line))
    return out


def find_starts(logs: dict[str, str]) -> list[tuple[float, str]]:
    """(time, service) of each process start found in the logs, oldest first."""
    out = []
    for service, text in logs.items():
        pattern = STARTS.get(service)
        if pattern is None:
            continue
        out += [(t, service) for t, msg in log_lines(text) if t is not None and pattern.search(msg)]
    return sorted(out)


def log_excerpt(text: str, keep: re.Pattern = LOG_KEEP, limit: int = LOG_LINES_PER_SERVICE,
                tail: int = LOG_TAIL) -> tuple[list[str], int]:
    """The kept lines (the newest `limit`), then the last `tail` lines; and how many were kept."""
    lines = text.splitlines()
    kept = [l for l in lines if keep.search(l)]
    out = kept[-limit:]
    tail_lines = [l for l in lines[-tail:] if l not in out[-tail:]]
    return out + (["…"] + tail_lines if tail_lines else []), len(kept)


def collector_errors(text: str) -> dict:
    """The collector's error lines by kind (BODS HTTP by status code): count, first, last."""
    out: dict[str, dict] = {}
    for t, msg in log_lines(text):
        for name, pattern in COLLECTOR_ERRORS.items():
            m = pattern.search(msg)
            if m:
                e = out.setdefault(f"bods_http_{m.group(1)}" if name == "bods_http" else name,
                                   {"n": 0, "first": iso(t), "last": None})
                e["n"] += 1
                e["last"] = iso(t)
    return out


# --------------------------------------------------------------------------
# 1. Latency
# --------------------------------------------------------------------------
def latency_frame(rows: list) -> pd.DataFrame:
    """One row per predicted report: times in epoch seconds, fetch_s and gps_s to storage."""
    df = pd.DataFrame(rows, columns=PRED_COLUMNS)
    df["t_pred"] = to_epoch(df["predicted_at"])
    df["t_fetch"] = to_epoch(df["fetched_at"])
    df["t_gps"] = to_epoch(df["recorded_at"])
    df["fetch_s"] = df["t_pred"] - df["t_fetch"]
    df["gps_s"] = df["t_pred"] - df["t_gps"]
    return df.sort_values(["t_pred", "vehicle_id"]).reset_index(drop=True)


def _group_rows(df: pd.DataFrame, key, label: Callable, target_s: float) -> list[dict]:
    out = []
    for k, g in df.groupby(key, sort=True):
        q = quant(g["fetch_s"], target_s)
        out.append({"key": label(k), "reports": int(len(g)), **{f"fetch_{a}": q.get(a) for a in
                    ("p50", "p95", "max", "share_le_target")}, "gps_p50": quant(g["gps_s"]).get("p50")})
    return out


def episodes(df: pd.DataFrame, target_s: float = TARGET_S, merge_s: float = EPISODE_MERGE_S,
             starts: Iterable[tuple[float, str]] = (), cause_window_s: float = CAUSE_WINDOW_S) -> list[dict]:
    """Runs of posting cycles that had a report over target_s, merged when less than
    merge_s apart, each with the latest start (worker, API, collector) up to cause_window_s
    before it."""
    if not len(df):
        return []
    cyc = df.groupby("t_pred").agg(over=("fetch_s", lambda s: int((s > target_s).sum())),
                                   n=("fetch_s", "size"), max_s=("fetch_s", "max")).reset_index()
    slow = cyc[cyc["over"] > 0]
    starts = sorted(starts)
    out: list[dict] = []
    for r in slow.itertuples(index=False):
        if out and r.t_pred - out[-1]["_end"] <= merge_s:
            e = out[-1]
            e.update(_end=r.t_pred, cycles=e["cycles"] + 1, reports_over=e["reports_over"] + r.over,
                     reports=e["reports"] + r.n, max_s=max(e["max_s"], float(r.max_s)))
        else:
            out.append({"_start": r.t_pred, "_end": r.t_pred, "cycles": 1, "reports_over": r.over,
                        "reports": r.n, "max_s": float(r.max_s)})
    for e in out:
        cause = [(t, s) for t, s in starts if 0 <= e["_start"] - t <= cause_window_s]
        e["cause"] = ({"service": cause[-1][1], "at": iso(cause[-1][0]),
                       "before_s": round(e["_start"] - cause[-1][0], 1)} if cause else None)
        e["start"], e["end"] = iso(e.pop("_start")), iso(e.pop("_end"))
    return out


def update_intervals(df: pd.DataFrame, max_gap_s: float = UPDATE_GAP_MAX_S) -> np.ndarray:
    """Seconds between consecutive predictions of the same bus (longer gaps are breaks)."""
    d = df.sort_values(["vehicle_id", "t_pred"])
    gaps = d.groupby("vehicle_id")["t_pred"].diff().to_numpy(dtype=np.float64)
    return gaps[np.isfinite(gaps) & (gaps > 0) & (gaps <= max_gap_s)]


def posting_gaps(t_pred: np.ndarray, max_gap_s: float = UPDATE_GAP_MAX_S) -> tuple[float, list[dict]]:
    """Hours with the worker posting (gaps ≤ max_gap_s between posts count) and the longer
    gaps: the stack was stopped, or no bus was running."""
    t = np.unique(np.asarray(t_pred, dtype=np.float64))
    d = np.diff(t)
    covered = float(d[d <= max_gap_s].sum()) / 3600
    gaps = [{"from": iso(t[i]), "to": iso(t[i + 1]), "s": float(d[i])} for i in np.flatnonzero(d > max_gap_s)]
    return covered, gaps


def latency_analysis(rows: list, target_s: float = TARGET_S,
                     starts: Iterable[tuple[float, str]] = ()) -> dict:
    df = latency_frame(rows)
    if not len(df):
        return {"reports": 0}
    hours = pd.to_datetime(df["t_pred"], unit="s", utc=True).dt.tz_convert(LONDON).dt.floor("h")
    fetch = quant(df["fetch_s"], target_s)
    covered_h, gaps = posting_gaps(df["t_pred"].to_numpy())
    return {
        "reports": int(len(df)), "predictions": int(df["n"].sum()),
        "cycles": int(df["t_pred"].nunique()), "vehicles": int(df["vehicle_id"].nunique()),
        "from": iso(df["t_pred"].min()), "to": iso(df["t_pred"].max()),
        "span_h": float((df["t_pred"].max() - df["t_pred"].min()) / 3600),
        "covered_h": covered_h, "gaps": gaps,
        "missing_fetched_at": int(df["t_fetch"].isna().sum()),
        "fetch": fetch, "gps": quant(df["gps_s"]),
        "meets_target": bool(fetch.get("n") and fetch["p95"] <= target_s),
        "by_line": sorted(_group_rows(df, "line", str, target_s), key=lambda r: _line_key(r["key"])),
        "by_hour": _group_rows(df.assign(hour=hours), "hour", lambda h: h.isoformat(), target_s),
        "episodes": episodes(df, target_s, starts=starts),
        "update_interval": quant(update_intervals(df)),
    }


# --------------------------------------------------------------------------
# 2. Freshness through the API
# --------------------------------------------------------------------------
def probe_api(base_url: str, duration_s: float = PROBE_S, every_s: float = PROBE_EVERY_S,
              get: Optional[Callable] = None, sleep: Callable = time.sleep,
              clock: Callable = time.time) -> dict:
    """Sample GET /predictions/latest and /vehicles: age of the predictions served (from
    predicted_at and from the GPS time) and the share of live buses with a prediction."""
    if get is None:
        import requests
        get = lambda url: requests.get(url, timeout=10).json()   # noqa: E731
    base = base_url.rstrip("/")
    pred_age, gps_age, samples, errors = [], [], [], []
    end = clock() + max(0.0, duration_s)
    while True:
        try:
            latest = get(base + "/predictions/latest")
            live = get(base + "/vehicles")
            now = clock()
            first: dict[str, dict] = {}
            for p in latest:
                first.setdefault(p["vehicle_id"], p)
            for p in first.values():
                pred_age.append(float(p["freshness_s"]))
                g = to_epoch([p.get("recorded_at")])[0]
                gps_age.append(now - g)
            live_ids = {v["vehicle_ref"] for v in live}
            covered = len(live_ids & set(first))
            samples.append({"at": iso(now), "buses_live": len(live_ids),
                            "buses_predicted": len(first), "live_with_prediction": covered})
        except Exception as e:  # noqa: BLE001 — an unreachable API is a result, not a crash
            errors.append(f"{type(e).__name__}: {e}"[:200])
        if clock() + every_s > end:
            break
        sleep(every_s)
    live_n = sum(s["buses_live"] for s in samples)
    return {"samples": len(samples), "errors": len(errors), "error_examples": errors[:3],
            "prediction_age": quant(pred_age), "gps_age": quant(gps_age),
            "coverage": (sum(s["live_with_prediction"] for s in samples) / live_n) if live_n else None,
            "per_sample": samples}


# --------------------------------------------------------------------------
# 3. Quotas
# --------------------------------------------------------------------------
def poller(times) -> dict:
    """Requests of one poller: count, rate per minute over its span, intervals."""
    t = np.sort(np.asarray(times, dtype=np.float64))
    t = t[np.isfinite(t)]
    out = coverage.intervals(t)
    span = float(t[-1] - t[0]) if len(t) > 1 else 0.0
    out["span_h"] = span / 3600
    out["per_min"] = (len(t) - 1) / (span / 60) if span > 0 else None
    return out


def combined(pollers: dict[str, np.ndarray], min_gap_s: float = BODS_MIN_GAP_S) -> dict:
    """All pollers of one key together, over the time they overlap: rate, and the requests
    that came less than min_gap_s after the previous one (BODS asks for at most one per 5 s)."""
    series = [np.sort(np.asarray(t, dtype=np.float64)) for t in pollers.values() if len(t)]
    if not series:
        return {"n": 0}
    lo = max(s[0] for s in series) if len(series) > 1 else series[0][0]
    hi = min(s[-1] for s in series) if len(series) > 1 else series[0][-1]
    t = np.sort(np.concatenate([s[(s >= lo) & (s <= hi)] for s in series]))
    d = np.diff(t)
    span = float(hi - lo)
    return {"pollers": len(series), "n": int(len(t)), "from": iso(lo), "to": iso(hi),
            "span_h": span / 3600, "per_min": (len(t) - 1) / (span / 60) if span > 0 else None,
            "under_min_gap": int((d < min_gap_s).sum()),
            "share_under_min_gap": float((d < min_gap_s).mean()) if len(d) else None,
            "min_gap_s": float(d.min()) if len(d) else None}


def tfl_usage(sources: dict[str, int], window_s: float) -> dict:
    """TfL requests per minute from the host database's raw_payloads (one row per disruption
    poll and per topology call; Countdown responses only when they changed, so its rate is
    taken from the schedule; none stored in the window = Countdown not running, as on the VM)."""
    minutes = window_s / 60
    disruptions = sources.get("tfl_disruption", 0) / minutes if minutes else 0.0
    topology = sources.get("tfl", 0) / minutes if minutes else 0.0
    countdown_active = sources.get("tfl_arrivals", 0) > 0
    countdown = COUNTDOWN_SCHEDULE_PER_MIN if countdown_active else 0.0
    total = countdown + disruptions + topology
    return {"countdown_stored": sources.get("tfl_arrivals", 0), "countdown_active": countdown_active,
            "countdown_per_min": countdown, "disruptions_per_min": disruptions,
            "topology_calls": sources.get("tfl", 0), "topology_per_min": topology,
            "total_per_min": total, "share_of_anonymous_limit": total / TFL_ANON_PER_MIN}


# --------------------------------------------------------------------------
# 4. Secrets
# --------------------------------------------------------------------------
def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines of a .env file (comments and blank lines skipped, quotes removed)."""
    out = {}
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip().strip("'\"")
    return out


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True)


def mask(value: str) -> str:
    return value[:2] + "…" + f"({len(value)} caracteres)"


def secrets_check(repo: Path = REPO_ROOT, env: Optional[dict] = None) -> dict:
    """Secrets outside Git. `env` = the settings in .env (read from repo/.env by default);
    the BODS key falls back to the BODS_API_KEY environment variable. Returns counts and
    masked values only."""
    repo = Path(repo)
    env = read_env_file(repo / ".env") if env is None else env
    tracked = [p for p in _git(repo, "ls-files", "-z").stdout.decode("utf-8", "replace").split("\0") if p]
    example = read_env_file(repo / ".env.example")
    key = env.get("BODS_API_KEY") or os.getenv("BODS_API_KEY") or ""
    out = {
        "env_tracked": ".env" in tracked,
        "env_ignored": _git(repo, "check-ignore", "-q", ".env").returncode == 0,
        "example_present": (repo / ".env.example").exists(),
        "example_secrets_empty": {k: example.get(k, None) in ("", None) for k in SECRET_NAMES[:2]},
        "internal_api_key_set": bool(env.get("INTERNAL_API_KEY")),
        "bods_key_known": bool(key),
        "tracked_files": len(tracked),
        "files_with_key": [], "history_commits_with_key": None, "keylike": [],
    }
    key_b = key.encode() if key else None
    for rel in tracked:
        path = repo / rel
        try:
            if not path.is_file() or path.stat().st_size > SCAN_MAX_BYTES:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if key_b and key_b in data:
            out["files_with_key"].append(rel)
        if b"\0" in data[:8192]:
            continue                                        # binary file
        for n, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
            for m in KEYLIKE.finditer(line):
                out["keylike"].append({"file": rel, "line": n, "name": m.group(1),
                                       "value": mask(m.group(2))})
    if key_b:
        out["history_commits_with_key"] = len(history_commits_with(repo, key_b))
    return out


def history_commits_with(repo: Path, needle: bytes) -> set[str]:
    """Commits (any branch) whose patch contains `needle`, read as a stream: the needle is
    never passed on a command line."""
    hits, current = set(), None
    with subprocess.Popen(["git", "-C", str(repo), "log", "--all", "-p", "--no-color",
                           "--no-ext-diff", "--diff-merges=first-parent", "--format=%x00commit %H"],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        assert proc.stdout is not None
        for line in proc.stdout:
            if line.startswith(b"\0commit "):
                current = line[8:].strip().decode()
            elif current and current not in hits and needle in line:
                hits.add(current)
    return hits


# --------------------------------------------------------------------------
# 5. Settings (NFR-02)
# --------------------------------------------------------------------------
def settings_table(config: dict) -> list[dict]:
    """Each service's command and environment, secret values replaced by definida / vazia."""
    out = []
    for name, svc in sorted((config.get("services") or {}).items()):
        env = svc.get("environment") or {}
        if isinstance(env, list):
            env = dict(e.partition("=")[::2] for e in env)
        shown = {}
        for k, v in sorted(env.items()):
            v = "" if v is None else str(v)
            shown[k] = ("definida" if v else "vazia") if k in SECRET_NAMES else v
        cmd = svc.get("command")
        out.append({"service": name, "command": " ".join(cmd) if isinstance(cmd, list) else cmd,
                    "environment": shown,
                    "volumes": [f"{v.get('source')}:{v.get('target')}" for v in svc.get("volumes") or []
                                if isinstance(v, dict)],
                    "restart": svc.get("restart")})
    return out


# --------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------
def run(project: str = "iacd", hours: float = 24.0, predictions_db: Optional[Path] = None,
        host_db: Optional[Path] = DB_PATH, api_url: Optional[str] = None,
        probe_s: float = PROBE_S, probe_every_s: float = PROBE_EVERY_S, repo: Path = REPO_ROOT,
        stack: Optional[Compose] = None, log: Callable[[str], None] = _log) -> tuple[dict, str]:
    """The report's data, and the text of the logs file."""
    stack = stack or Compose(project)
    now = time.time()
    since_t = now - hours * 3600
    since = iso(since_t)
    api_url = api_url or f"http://127.0.0.1:{os.getenv('API_PORT') or 8000}"
    warnings: list[str] = []
    r: dict = {"version": VALIDATION_VERSION, "generated_at": iso(now), "project": project,
               "hours": hours, "since": since, "api_url": api_url, "target_s": TARGET_S,
               "predictions_source": str(predictions_db) if predictions_db else f"{project}/api (runtime backend)",
               "host_db": str(host_db) if host_db else None, "warnings": warnings}

    def section(name: str, fn: Callable):
        t0 = time.monotonic()
        try:
            r[name] = fn()
        except Exception as e:  # noqa: BLE001 — one failing part must not lose the others
            r[name] = None
            warnings.append(f"{name}: {type(e).__name__}: {e}")
        log(f"{name} in {time.monotonic() - t0:.1f} s")

    # Logs first: the starts explain the latency episodes.
    logs: dict[str, str] = {}

    def get_logs():
        services = [s["Service"] for s in stack.ps()]
        for s in sorted(set(services)):
            logs[s] = stack.logs(s, since)
        return {s: {"lines": len(t.splitlines()), "starts": [iso(t) for t, sv in find_starts({s: t})]}
                for s, t in logs.items()}
    section("logs", get_logs)
    starts = find_starts(logs)

    def latency():
        q = {"pred": (PRED_SQL, [since])}
        res = local_sql(predictions_db, q) if predictions_db else stack.sql("api", "/data/predictions.db", q)
        return latency_analysis(_rows(res, "pred"), TARGET_S, starts)
    section("latency", latency)

    def probe():
        return probe_api(api_url, probe_s, probe_every_s)
    if probe_s >= 0:
        section("probe", probe)

    def quotas():
        q = {"bods": (FETCH_SQL, ["bods", since]), "sources": (SOURCES_SQL, [since])}
        pollers, out = {}, {}
        compose_res = stack.sql("collector", "/data/bus_data.db", q)
        pollers["compose"] = to_epoch(row[0] for row in _rows(compose_res, "bods"))
        if host_db and Path(host_db).exists():
            host_res = local_sql(Path(host_db), q)
            pollers["host"] = to_epoch(row[0] for row in _rows(host_res, "bods"))
            out["tfl"] = tfl_usage(dict(_rows(host_res, "sources")), now - since_t)
        else:
            out["tfl"] = tfl_usage(dict(_rows(compose_res, "sources")), now - since_t)
            if host_db:
                warnings.append(f"base de dados do PC não encontrada ({host_db}): coletor do PC não medido")
        out["pollers"] = {k: poller(v) for k, v in pollers.items()}
        out["combined"] = combined(pollers)
        out["collector_log_errors"] = collector_errors(logs.get("collector", ""))
        out["limits"] = LIMITS
        return out
    section("quotas", quotas)

    section("secrets", lambda: secrets_check(repo))

    def settings():
        return settings_table(stack.config())
    section("settings", settings)

    def state():
        ps = [{"service": s.get("Service"), "state": s.get("State"), "health": s.get("Health"),
               "status": s.get("Status")} for s in stack.ps()]
        try:
            worker = json.loads(stack.read_text("worker", "/data/worker_status.json"))
        except (ComposeError, ValueError) as e:
            worker = {"error": str(e)}
        return {"services": ps, "worker": worker}
    section("state", state)

    lat = r.get("latency") or {}
    if lat.get("reports") and lat.get("covered_h", 0) < 0.8 * hours:
        warnings.append(f"janela parcial: o worker enviou previsões durante {num(lat['covered_h'], 1)} h "
                        f"das {num(hours, 0)} h pedidas (a primeira a {_when(lat.get('from'))})")
    return r, logs_file_text(r, logs, env_secret_values(repo))


SECRET_IN_TEXT = re.compile(r"(?i)\b(api[_-]?key|token|secret|password|authorization)"
                            r"(\b[\"']?\s*[:=]\s*[\"']?(?:token\s+|bearer\s+)?)([A-Za-z0-9_\-.]{8,})")


def redact(text: str, values: Iterable[str] = ()) -> str:
    """The text with the given secret values, and any `key=...`-like value, replaced: run on
    log lines before they are written to a file."""
    for v in sorted({v for v in values if v and len(v) >= 8}, key=len, reverse=True):
        text = text.replace(v, "<redacted>")
    return SECRET_IN_TEXT.sub(lambda m: m.group(1) + m.group(2) + "<redacted>", text)


def env_secret_values(repo: Path = REPO_ROOT) -> list[str]:
    """Values of the secret settings, from .env and from this process's environment."""
    env = read_env_file(Path(repo) / ".env")
    return [v for k in SECRET_NAMES for v in (env.get(k), os.getenv(k)) if v]


def logs_file_text(r: dict, logs: dict[str, str], secret_values: Iterable[str] = ()) -> str:
    out = [f"# T20 validation logs, project {r['project']}, since {r['since']} "
           f"(generated {r['generated_at']}): start, warning and error lines, then the last "
           f"{LOG_TAIL} lines of each service.", ""]
    for service in sorted(logs):
        lines, kept = log_excerpt(logs[service])
        out += [f"## {service}: {len(logs[service].splitlines())} lines, {kept} kept"
                + (f" (the newest {LOG_LINES_PER_SERVICE} shown)" if kept > LOG_LINES_PER_SERVICE else ""),
                *lines, ""]
    return redact("\n".join(out), secret_values)


# --------------------------------------------------------------------------
# Report (Portuguese)
# --------------------------------------------------------------------------
def _when(v) -> str:
    """ISO text or epoch → 08/12 14:05:09 (London = UTC in December)."""
    if v is None:
        return "—"
    t = pd.Timestamp(v, unit="s", tz="UTC") if isinstance(v, (int, float)) else pd.Timestamp(v)
    if t.tzinfo is None:
        t = t.tz_localize("UTC")
    return t.tz_convert(LONDON).strftime("%d/%m %H:%M:%S")


def _dur(seconds: float) -> str:
    """Duration in words: 7,3 h / 12 min."""
    return f"{num(seconds / 3600, 1)} h" if seconds >= 3600 else f"{num(seconds / 60, 0)} min"


def _s(v, nd: int = 1) -> str:
    return "—" if v is None else f"{num(v, nd)} s"


def _q_row(label: str, q: dict, target: bool = False) -> list[str]:
    row = [label, num(q.get("n")), _s(q.get("p50")), _s(q.get("p95")), _s(q.get("p99")), _s(q.get("max"))]
    if target:
        row.append(pct(q.get("share_le_target"), 2))
    return row


def _yes(v: Optional[bool]) -> str:
    return "—" if v is None else ("sim" if v else "não")


SERVICE_PT = {"worker": "worker", "api": "API", "collector": "coletor"}


def report_markdown(r: dict) -> str:
    L: list[str] = []
    add = L.append
    lat, probe, quo, sec = (r.get("latency") or {}), r.get("probe"), (r.get("quotas") or {}), (r.get("secrets") or {})
    add(f"# Validação ponta a ponta do stack (T20) — {_when(r['generated_at'])} UTC")
    add("")
    add(f"Gerado por `Demo/validation.py` {r['version']} (`docs/validacao.md`). Só leitura: nada no "
        f"stack é alterado. Horas de Londres (iguais a UTC em dezembro).")
    add("")
    add("## Entradas")
    add("")
    add(f"- **Stack:** projeto Docker Compose `{r['project']}`; API em {r['api_url']}.")
    add(f"- **Janela:** últimas {num(r['hours'], 0)} h (desde {_when(r['since'])}); a API guarda as "
        f"previsões 24 h.")
    add(f"- **Previsões:** `{r['predictions_source']}`, lida só para leitura dentro do contentor.")
    if r.get("host_db"):
        add(f"- **Coletor do PC (quotas):** `{r['host_db']}`, só leitura.")
    add("")

    # Summary
    add("## Resumo")
    add("")
    rows = []
    f = lat.get("fetch") or {}
    if f.get("n"):
        rows.append(["NFR-01: fetch → previsão gravada, p95 (meta ≤ 30 s)",
                     f"{_s(f['p95'])}: {'cumprido' if lat['meets_target'] else 'NÃO cumprido'}; "
                     f"{pct(f['share_le_target'], 2)} dos {num(f['n'])} relatos em ≤ 30 s"])
        g = lat.get("gps") or {}
        rows.append(["Hora GPS → previsão gravada", f"p50 {_s(g.get('p50'))}, p95 {_s(g.get('p95'))}"])
    else:
        rows.append(["NFR-01", "sem previsões na janela"])
    if probe:
        pa = probe.get("prediction_age") or {}
        rows.append(["Frescura na API (idade das previsões servidas)",
                     f"p50 {_s(pa.get('p50'))}, máx. {_s(pa.get('max'))}; autocarros ativos com previsão: "
                     f"{pct(probe.get('coverage'))}"])
    comb = quo.get("combined") or {}
    if comb.get("n"):
        rows.append(["Quotas BODS (uma chave)",
                     f"{num(comb.get('per_min'), 1)} pedidos/min de {comb['pollers']} coletor(es); "
                     f"a menos de 5 s do anterior: {pct(comb.get('share_under_min_gap'), 1)}"])
    tfl = quo.get("tfl")
    if tfl:
        rows.append(["Quotas TfL (sem chave)", f"{num(tfl['total_per_min'], 1)} pedidos/min "
                     f"({pct(tfl['share_of_anonymous_limit'])} do limite de 50/min)"])
    if sec:
        rows.append(["Segredos fora do Git",
                     f".env ignorado: {_yes(sec.get('env_ignored'))}; chave BODS em ficheiros do Git: "
                     f"{len(sec.get('files_with_key') or []) if sec.get('bods_key_known') else '—'}; "
                     f"commits do histórico com a chave: {num(sec.get('history_commits_with_key'))}"])
    add_table = lambda h, rs, a="": L.extend(table(h, rs, a))   # noqa: E731
    add_table(["Ponto", "Resultado"], rows, "ll")

    # 1. Latency
    add("## 1. Latência (NFR-01)")
    add("")
    add("Uma execução = um relato GPS previsto (todas as paragens à frente numa só previsão). O "
        "relógio começa quando o coletor iniciou o pedido ao BODS que trouxe o relato (`fetched_at`, o "
        "primeiro fetch) e pára quando a API gravou a previsão (`predicted_at`). Inclui o pedido ao "
        "BODS, a espera pelo ciclo do worker (10 s), o matching, as features, os modelos e o POST.")
    add("")
    if lat.get("reports"):
        add(f"Previsões de {_when(lat['from'])} a {_when(lat['to'])}, com envios durante "
            f"{num(lat.get('covered_h'), 1)} h: {num(lat['reports'])} relatos de {num(lat['vehicles'])} autocarros, "
            f"{num(lat['predictions'])} previsões por paragem, {num(lat['cycles'])} envios. Sem `fetched_at`: "
            f"{num(lat['missing_fetched_at'])}.")
        if lat.get("gaps"):
            add("")
            add(f"Intervalos sem envios de mais de {num(UPDATE_GAP_MAX_S / 60, 0)} min (worker parado, ou "
                "nenhum autocarro a circular): " + "; ".join(
                    f"{_when(g['from'])} a {_when(g['to'])} ({_dur(g['s'])})" for g in lat["gaps"]) + ".")
        add("")
        add_table(["Medida", "Relatos", "p50", "p95", "p99", "Máximo", "≤ 30 s"],
                  [_q_row("Fetch → previsão gravada", lat["fetch"], True),
                   _q_row("Hora GPS → previsão gravada", {**lat["gps"], "share_le_target": None}, True)])
        add("A hora GPS fica cerca de 27 s antes do primeiro fetch (atraso do próprio BODS, "
            "`docs/cobertura_dados.md`), fora do controlo do sistema.")
        add("")
        add("### 1.1 Por linha")
        add("")
        add_table(["Linha", "Relatos", "p50", "p95", "Máximo", "≤ 30 s"],
                  [[x["key"], num(x["reports"]), _s(x["fetch_p50"]), _s(x["fetch_p95"]), _s(x["fetch_max"]),
                    pct(x["fetch_share_le_target"], 2)] for x in lat["by_line"]])
        add("### 1.2 Por hora")
        add("")
        add_table(["Hora", "Relatos", "p50", "p95", "Máximo", "≤ 30 s"],
                  [[_when(x["key"])[:-3], num(x["reports"]), _s(x["fetch_p50"]), _s(x["fetch_p95"]),
                    _s(x["fetch_max"]), pct(x["fetch_share_le_target"], 2)] for x in lat["by_hour"]])
        add("### 1.3 Episódios acima de 30 s")
        add("")
        eps = lat["episodes"]
        if not eps:
            add("Nenhum envio com relatos acima de 30 s.")
            add("")
        else:
            add("Envios com algum relato acima de 30 s, juntos quando a menos de 5 min uns dos outros. "
                "Causa provável: um arranque nos 5 min anteriores, nos logs dos contentores.")
            add("")
            add_table(["Início", "Fim", "Envios", "Relatos > 30 s", "Máximo", "Causa provável"],
                      [[_when(e["start"]), _when(e["end"]), num(e["cycles"]),
                        f"{num(e['reports_over'])} de {num(e['reports'])}", _s(e["max_s"]),
                        (f"arranque do {SERVICE_PT.get(e['cause']['service'], e['cause']['service'])} às "
                         f"{_when(e['cause']['at'])[6:]} ({num(e['cause']['before_s'], 0)} s antes)")
                        if e["cause"] else "—"] for e in eps], "llrrrl")
    else:
        add("Sem previsões na janela.")
        add("")

    # 2. Freshness
    add("## 2. Frescura")
    add("")
    ui = lat.get("update_interval") or {}
    if ui.get("n"):
        add(f"- **Renovação da previsão de cada autocarro** (intervalos ≤ 300 s entre previsões "
            f"seguidas): p50 {_s(ui['p50'])}, p95 {_s(ui['p95'])}. Segue o ritmo dos relatos GPS "
            f"(um a cada ~49 s por autocarro).")
    if probe:
        pa, ga = probe.get("prediction_age") or {}, probe.get("gps_age") or {}
        add(f"- **Na API** ({num(probe['samples'])} amostras de `/predictions/latest` e `/vehicles`, uma a "
            f"cada {num(PROBE_EVERY_S, 0)} s; erros: {num(probe['errors'])}):")
        add(f"  - idade das previsões servidas (agora − `predicted_at`): p50 {_s(pa.get('p50'))}, "
            f"p95 {_s(pa.get('p95'))}, máx. {_s(pa.get('max'))};")
        add(f"  - idade da posição GPS por trás delas: p50 {_s(ga.get('p50'))}, p95 {_s(ga.get('p95'))};")
        add(f"  - autocarros ativos (`/vehicles`, sinal ≤ 300 s) com previsão atual: {pct(probe.get('coverage'))}. "
            f"Os outros estão parados no terminal depois do fim da rota ou fora do percurso, que o "
            f"worker não prevê (`docs/servico_inferencia.md` §3).")
        if probe.get("error_examples"):
            add(f"  - erros: {'; '.join(probe['error_examples'])}")
    add("")

    # 3. Quotas
    add("## 3. Quotas das APIs (CON-01)")
    add("")
    add("Limites publicados:")
    add("")
    for v in (quo.get("limits") or LIMITS).values():
        add(f"- {v}.")
    add("")
    pol = quo.get("pollers") or {}
    if pol:
        names = {"host": "Coletor do PC (dados de treino)", "compose": "Coletor do Compose (stack)"}
        add_table(["Coletor BODS", "Pedidos", "Desde", "Pedidos/min", "Intervalo mediano", "p95", "Máximo"],
                  [[names.get(k, k), num(v["n"]), _when(v["from"]), num(v.get("per_min"), 2),
                    _s(v.get("median_s")), _s(v.get("p95_s")), _s(v.get("max_s"))] for k, v in pol.items()])
    if comb.get("n") and comb["pollers"] > 1:
        add(f"Os {comb['pollers']} coletores usam a mesma chave. No período em que correm ao mesmo tempo "
            f"({_when(comb['from'])} a {_when(comb['to'])}): {num(comb.get('per_min'), 2)} pedidos/min, "
            f"em média um a cada {_s(60 / comb['per_min'] if comb.get('per_min') else None)}; "
            f"pedidos a menos de 5 s do anterior: {num(comb['under_min_gap'])} "
            f"({pct(comb.get('share_under_min_gap'), 1)}); menor intervalo {_s(comb.get('min_gap_s'), 2)}.")
        add("")
        if comb.get("under_min_gap"):
            add("Cada coletor pede a cada 25 s, mas os dois não estão coordenados: quando ficam em fase, "
                "fazem dois pedidos com poucos segundos de intervalo, abaixo dos 5 s que o BODS pede. "
                "Acaba no congelamento dos dados de treino (fim de 13/12), quando o coletor do PC pára e "
                "fica só o do stack.")
            add("")
    elif comb.get("n"):
        add(f"Um só coletor com esta chave: {num(comb.get('per_min'), 2)} pedidos/min; pedidos a menos de "
            f"5 s do anterior: {num(comb['under_min_gap'])}.")
        add("")
    if tfl:
        countdown = (f"Countdown {num(tfl['countdown_per_min'], 1)}/min (um pedido para as três linhas a "
                     f"cada 30 s; {num(tfl['countdown_stored'])} respostas novas guardadas)"
                     if tfl.get("countdown_active", True) else
                     "Countdown inativo nesta instalação (nenhuma resposta guardada na janela)")
        add(f"**TfL** (coletor e Countdown, se ativo, num só IP): {countdown}, disrupções {num(tfl['disruptions_per_min'], 2)}/min, topologia "
            f"{num(tfl['topology_calls'])} pedidos ({TOPOLOGY_CALLS_PER_START} por arranque do coletor). "
            f"Total {num(tfl['total_per_min'], 2)}/min, {pct(tfl['share_of_anonymous_limit'])} do limite "
            f"sem chave.")
        add("")
    errs = quo.get("collector_log_errors")
    if errs is not None:
        kinds = {"bods_network": "erro de rede no pedido ao BODS", "malformed": "XML inválido",
                 "poll_failed": "ciclo falhado", "tfl": "erro TfL"}
        add("Erros no log do coletor do Compose na janela (o coletor regista o erro e tenta de novo no "
            "ciclo seguinte; NFR-03): "
            + ("; ".join(f"{kinds.get(k, k.replace('bods_http_', 'BODS HTTP '))}: {num(v['n'])} "
                         f"({_when(v['first'])}–{_when(v['last'])[6:]})" for k, v in sorted(errs.items()))
               if errs else "nenhum")
            + ". O log do coletor do PC fica na janela do PowerShell e não é guardado.")
        add("")

    # 4. Secrets
    add("## 4. Segredos")
    add("")
    if sec:
        ex = sec.get("example_secrets_empty") or {}
        add_table(["Verificação", "Resultado"], [
            ["`.env` fora do Git (não seguido e em `.gitignore`)",
             f"seguido: {_yes(sec['env_tracked'])}; ignorado: {_yes(sec['env_ignored'])}"],
            ["`.env.example` sem valores secretos", ", ".join(f"{k} vazia: {_yes(v)}" for k, v in ex.items())],
            ["Chave BODS em ficheiros seguidos", (f"{len(sec['files_with_key'])} de {num(sec['tracked_files'])}"
                                                  + (f" ({', '.join(sec['files_with_key'])})" if sec['files_with_key'] else ""))
             if sec["bods_key_known"] else "não verificado (sem chave em .env)"],
            ["Commits do histórico que acrescentam ou removem a chave BODS (com merges)",
             num(sec.get("history_commits_with_key"))],
            ["Valores com aspeto de chave em ficheiros seguidos", num(len(sec["keylike"]))],
            ["`INTERNAL_API_KEY` (envios do worker para a API)", "definida" if sec["internal_api_key_set"] else "vazia"],
        ], "ll")
        for k in sec["keylike"][:10]:
            add(f"- `{k['file']}:{k['line']}` {k['name']} = {k['value']}")
        if sec["keylike"]:
            add("")
        add("A chave BODS antiga está em commits do histórico (limitação conhecida): a rotação fica para "
            "depois da entrega. No Compose os segredos passam como variáveis de ambiente, visíveis com "
            "`docker inspect`; o Kubernetes (T19) usa Secrets.")
        add("")

    # 5. Settings
    add("## 5. Configuração externa (NFR-02)")
    add("")
    st = r.get("settings") or []
    if st:
        add("Definições de cada serviço, de `docker compose config` (lidas do `.env`; os valores "
            "secretos aparecem só como «definida» ou «vazia»):")
        add("")
        add_table(["Serviço", "Definições"],
                  [[f"`{s['service']}`", "; ".join(f"{k}={v}" for k, v in s["environment"].items()) or "—"]
                   for s in st], "ll")
        add("Modelos: pasta `/data/models` do volume; o worker usa o par de produção mais recente e troca "
            "sem reinício (`docs/servico_inferencia.md` §4).")
        add("")

    # 6. State
    add("## 6. Estado do stack")
    add("")
    state = r.get("state") or {}
    if state.get("services"):
        add_table(["Serviço", "Estado", "Saúde", "Docker"],
                  [[s["service"], s["state"] or "—", s["health"] or "—", s["status"] or "—"]
                   for s in state["services"]], "llll")
    w = state.get("worker") or {}
    if w and "error" not in w:
        lat_w = (w.get("latency") or {}).get("from_fetch_s") or {}
        add(f"Worker: estado `{w.get('state')}`, modelos `{w.get('models')}`, ciclo {num(w.get('cycle_s'), 2)} s, "
            f"{num(w.get('trips'))} viagens; último envio fetch → fim p95 {_s(lat_w.get('p95'))}.")
        add("")
    lg = r.get("logs") or {}
    if lg:
        add("Arranques nos logs da janela: " + "; ".join(
            f"{SERVICE_PT.get(s, s)} {', '.join(_when(t) for t in v['starts']) or 'nenhum'}" for s, v in sorted(lg.items()))
            + ". Linhas de arranque, avisos e erros no ficheiro `_logs.txt` deste relatório.")
        add("")

    if r["warnings"]:
        add("## Avisos")
        add("")
        for w_ in r["warnings"]:
            add(f"- {w_}")
        add("")
    return "\n".join(L).rstrip() + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--project", default="iacd", help="Docker Compose project (default: iacd)")
    parser.add_argument("--hours", type=float, default=24.0, help="window (default 24 h)")
    parser.add_argument("--predictions-db", type=Path, help="a local copy of predictions.db instead of the container")
    parser.add_argument("--host-db", type=Path, default=DB_PATH,
                        help=f"the host collector's database, for the quotas (default: {DB_PATH})")
    parser.add_argument("--no-host-db", action="store_true", help="skip the host collector")
    parser.add_argument("--api-url", help="API base URL (default http://127.0.0.1:$API_PORT or 8000)")
    parser.add_argument("--probe-s", type=float, default=PROBE_S,
                        help=f"seconds of API sampling (default {PROBE_S:g}; -1 skips it)")
    parser.add_argument("--repo", type=Path, default=REPO_ROOT)
    parser.add_argument("--out-dir", type=Path, default=DATA_DIR / "reports")
    parser.add_argument("--no-save", action="store_true", help="print the report, save nothing")
    args = parser.parse_args(argv)

    result, logs_text = run(args.project, args.hours, args.predictions_db,
                            None if args.no_host_db else args.host_db, args.api_url, args.probe_s,
                            PROBE_EVERY_S, args.repo)
    md = report_markdown(result)
    if args.no_save:
        sys.stdout.reconfigure(encoding="utf-8")
        print(md)
        return 0
    md_path, json_path = save(result, md, args.out_dir, "validation")
    logs_path = md_path.with_name(md_path.stem + "_logs.txt")
    logs_path.write_text(logs_text, encoding="utf-8")
    print(f"Report: {md_path}\nData:   {json_path}\nLogs:   {logs_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
