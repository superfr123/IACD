r"""
resilience.py — Scripted faults on a throwaway copy of the stack: recovery, persistence, settings (task T20).

Starts the Compose services collector, api and worker as a separate project (default
"iacd-test": its own volume and network, API on 127.0.0.1:8001), copies the newest
deployment models into it and then, one scenario at a time, breaks something and measures
how long the stack takes to recover (NFR-03), whether the data survives (persistence),
whether settings change without code (NFR-02) and whether the API refuses posts without
the key. Docs: docs/validacao.md §3.

    auth               POST /predictions/batch without X-API-Key, and with a wrong one
    api_stop           API stopped 60 s, then started
    api_pause          API frozen 40 s (docker pause): the worker's post times out after 10 s
    worker_restart     docker compose restart worker
    collector_exit     the collector process ends by itself; Docker's restart policy restarts it
    collector_network  the collector off the network 60 s (no BODS), then back
    postgres_stop      PostgreSQL stopped 45 s, then started (default runtime)
    db_lock_short      legacy SQLite only: bus_data.db locked 15 s
    db_lock_long       legacy SQLite only: bus_data.db locked 45 s
    config             the API recreated with ALERT_RISK_MEDIUM=0.40, then restored
    persistence        docker compose down (volume kept), then up -d

A probe container on the test volume (test network for PostgreSQL, none for SQLite) reads,
every ~3 s, the last BODS fetch, last prediction, counts and worker_status.json; the host checks
/health and docker compose ps. Each scenario records the fault window, the recovery times
(API answering, new BODS fetch, new prediction, every service healthy), the worker states
and error lines seen, and its container logs (resilience_<stamp>_logs.txt).

Safety: accepts only disposable iacd-test / iacd-test-* project names; uses already built
images, never starts countdown, and removes only its owned test volumes unless --keep.
Existing projects require --reuse --keep; use a fresh name otherwise.
The test collector is a third BODS poller with the same key while it runs (~10 min).

Run (host, Docker running):
    $env:IACD_DATA_DIR = "C:\IACD_data"     # models are copied from its models/ and datasets/
    python Demo/resilience.py --no-save
    python Demo/resilience.py --out-dir reports
    python Demo/resilience.py --scenarios api_stop,worker_restart --keep
"""
from __future__ import annotations

import argparse
import json
import re
import secrets
import statistics
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

try:
    import validation
    from contract import DATA_DIR
    from report_md import num, save, table
    from validation import iso, to_epoch
except ModuleNotFoundError:  # imported as Demo.resilience from the repository root
    from Demo import validation
    from Demo.contract import DATA_DIR
    from Demo.report_md import num, save, table
    from Demo.validation import iso, to_epoch

RESILIENCE_VERSION = "t20.2"
PROJECT = "iacd-test"
API_PORT = 8001
SERVICES = ("collector", "api", "worker")
PROBE_EVERY_S = 3.0
READY_TIMEOUT_S = 600.0          # a fresh volume needs the topology and a few BODS fetches
READY_PREDICTION_S = 90.0        # "ready": a prediction stored in the last 90 s
RECOVERY_LIMIT_S = 120.0         # pass: a new prediction within 120 s of the fault's end
HEALTHY_LIMIT_S = 180.0          # pass: every service healthy within 180 s
OBSERVE_MAX_S = 240.0            # watch at most this long after a fault
ERROR_RE = re.compile(r"error|exception|traceback|timed out|timeout|locked|refused|failed|"
                      r"unreachable", re.I)
WORKER_CYCLE_RE = re.compile(r"cycle (\d+) running .*fetch → post p50 (\d+) s, p95 (\d+) s")
WORKER_STATE_RE = re.compile(r"\bcycle \d+ ([a-z_]+) |^\S+ (stopped)\b")

PROBE_CODE = r"""
import json, os, sqlite3, time
out = {"now": time.time()}
def q(db, sql):
    try:
        if os.getenv("IACD_DB_BACKEND") == "postgres":
            import storage
            c = storage.connect_postgres(readonly=True)
        else:
            c = sqlite3.connect("file:" + db + "?mode=ro", uri=True, timeout=1)
        try:
            return list(c.execute(sql).fetchone())
        finally:
            c.close()
    except Exception as e:
        return {"error": str(e)}
out["bods"] = q("/data/bus_data.db", "SELECT MAX(fetched_at), COUNT(*) FROM raw_payloads WHERE source = 'bods'")
out["obs"] = q("/data/bus_data.db", "SELECT COUNT(*) FROM vehicle_observations")
out["pred"] = q("/data/predictions.db", "SELECT MAX(predicted_at), COUNT(*) FROM predictions WHERE is_mock = 0")
out["alerts"] = q("/data/predictions.db", "SELECT COUNT(*) FROM alerts")
try:
    with open("/data/worker_status.json", encoding="utf-8") as f:
        w = json.load(f)
    out["worker"] = {k: w.get(k) for k in ("state", "post_ok", "cycles", "last_cycle_at", "models", "error")}
except Exception as e:
    out["worker"] = {"error": str(e)}
out["models"] = sorted(os.listdir("/data/models")) if os.path.isdir("/data/models") else []
print(json.dumps(out))
"""

LOCK_CODE = r"""
import json, sqlite3, time
c = sqlite3.connect("/data/bus_data.db", timeout=10, isolation_level=None)
t = time.time()
c.execute("BEGIN EXCLUSIVE")
got = time.time()
time.sleep(__SECONDS__)
c.execute("ROLLBACK")
c.close()
print(json.dumps({"waited_s": got - t, "held_s": time.time() - got}))
"""

# Every BODS fetch and every stored prediction since a time: recovery measured on the
# database timestamps rather than on the ~3 s samples.
EVENTS_CODE = r"""
import json, os, sqlite3
since = __SINCE__
def col(db, sql):
    try:
        if os.getenv("IACD_DB_BACKEND") == "postgres":
            import storage
            c = storage.connect_postgres(readonly=True)
        else:
            c = sqlite3.connect("file:" + db + "?mode=ro", uri=True, timeout=20)
        try:
            return [r[0] for r in c.execute(sql, (since,))]
        finally:
            c.close()
    except Exception as e:
        return {"error": str(e)}
print(json.dumps({
    "bods": col("/data/bus_data.db", "SELECT fetched_at FROM raw_payloads WHERE source = 'bods' "
                "AND fetched_at >= ? ORDER BY fetched_at"),
    "pred": col("/data/predictions.db", "SELECT DISTINCT predicted_at FROM predictions "
                "WHERE is_mock = 0 AND predicted_at >= ? ORDER BY predicted_at")}))
"""


def _log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# The throwaway stack
# --------------------------------------------------------------------------
class TestStack(validation.Compose):
    """docker compose -p <test project>, never the real one, plus a probe container."""

    def __init__(self, project: str = PROJECT, api_port: int = API_PORT,
                 runner: Callable = subprocess.run, internal_key: Optional[str] = None):
        if not re.fullmatch(r"iacd-test(?:-[a-z0-9][a-z0-9_-]*)?", project):
            raise ValueError(
                "fault tests require a disposable project named iacd-test or iacd-test-*"
            )
        # The test stack gets its own random internal key (never printed): the auth scenario
        # then tests the 401 path, whatever the real .env holds.
        key = secrets.token_urlsafe(24) if internal_key is None else internal_key
        super().__init__(project, env={"API_PORT": str(api_port), "INTERNAL_API_KEY": key},
                         runner=runner)
        self.api_port = api_port
        self.api_url = f"http://127.0.0.1:{api_port}"
        self.probe_name = f"{project}-probe"
        self.volume = f"{project}_iacd-data"
        self.network = f"{project}_default"
        self.postgres = False

    def docker(self, *args: str, **kw) -> subprocess.CompletedProcess:
        return self.run(*args, compose=False, **kw)

    def up(self, *services: str, extra_env: Optional[dict] = None, timeout: float = 600) -> None:
        saved = self.env
        self.env = {**saved, **(extra_env or {})}
        try:
            self.run("up", "-d", "--no-build", *services, timeout=timeout)
        finally:
            self.env = saved

    def exists(self) -> bool:
        return bool(self.run("ps", "-a", "-q", check=False).stdout.strip())

    def container_id(self, service: str) -> str:
        cid = self.run("ps", "-q", service).stdout.strip()
        if not cid:
            raise validation.ComposeError(f"{service} is not running")
        return cid.splitlines()[0]

    def restart_count(self, service: str) -> Optional[int]:
        try:
            out = self.docker("inspect", "-f", "{{.RestartCount}}", self.container_id(service))
            return int(out.stdout.strip())
        except (validation.ComposeError, ValueError):
            return None

    def start_probe(self, image: Optional[str] = None) -> None:
        config = self.config()["services"]["collector"]
        env = config.get("environment") or {}
        self.postgres = env.get("IACD_DB_BACKEND") == "postgres"
        image = image or config["image"]
        options = []
        if self.postgres:
            for k in ("IACD_DB_BACKEND", "POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_DB",
                      "POSTGRES_USER", "POSTGRES_PASSWORD"):
                if k in env:
                    self.env[k] = str(env[k])
                    options += ["-e", k]  # value inherited, not in command line
        self.docker("rm", "-f", self.probe_name, check=False)
        self.docker("run", "-d", "--name", self.probe_name, "--network",
                    self.network if self.postgres else "none", *options,
                    "-v", f"{self.volume}:/data", "--entrypoint", "python", image,
                    "-c", "import time; time.sleep(10**9)")

    def probe_py(self, code: str, timeout: float = 30):
        out = self.docker("exec", "-i", self.probe_name, "python", "-", input=code,
                          timeout=timeout).stdout
        lines = [l for l in out.strip().splitlines() if l.strip()]
        if not lines:
            raise validation.ComposeError("no output from the probe")
        return json.loads(lines[-1])

    def events(self, since_vm: float) -> dict:
        """BODS fetch times and prediction times (Docker VM clock, epoch) since since_vm."""
        out = self.probe_py(EVENTS_CODE.replace("__SINCE__", repr(iso(since_vm))), timeout=60)
        return {k: (v if isinstance(v, dict) else [float(x) for x in to_epoch(v)]) for k, v in out.items()}

    def copy_models(self, paths: list[Path]) -> None:
        """Into /data/models of the volume, through the probe: .joblib and history first,
        the .json files last (the worker finds models by their .json)."""
        self.probe_py("import os, json; os.makedirs('/data/models', exist_ok=True); print('{}')")
        for p in sorted(paths, key=lambda p: (p.suffix == ".json" and not p.name.startswith("history_"), p.name)):
            self.docker("cp", str(p), f"{self.probe_name}:/data/models/")

    def teardown(self) -> None:
        self.docker("rm", "-f", self.probe_name, check=False)
        self.run("down", "-v", "--remove-orphans", check=False, timeout=300)


def model_files(models_dir: Path, datasets_dir: Path) -> list[Path]:
    """The newest deployment ETA + risk pair and its history file, with their .joblib files."""
    try:
        import worker
    except ModuleNotFoundError:
        from Demo import worker
    found = worker.find_models(models_dir, datasets_dir)
    if found is None:
        raise FileNotFoundError(f"no deployment eta_/risk_ pair with its history file in {models_dir}")
    eta, risk, hist = (Path(p) for p in found)
    return [eta.with_suffix(".joblib"), risk.with_suffix(".joblib"), hist, eta, risk]


# --------------------------------------------------------------------------
# Sampling
# --------------------------------------------------------------------------
def http_get_json(url: str, timeout: float = 2.0):
    import requests
    r = requests.get(url, timeout=timeout)
    return r.status_code, (r.json() if r.headers.get("content-type", "").startswith("application/json") else None)


def take_sample(stack: TestStack, get: Callable = http_get_json, clock: Callable = time.time) -> dict:
    """One probe of the stack (host times in `t`; database times stay in the VM clock)."""
    s: dict = {"t": clock()}
    try:
        p = stack.probe_py(PROBE_CODE, timeout=20)
        s["t_after"] = clock()
        s["vm_now"] = p.get("now")
        for key, cols in (("bods", ("bods_last", "bods_n")), ("pred", ("pred_last", "pred_n")),
                          ("obs", ("obs_n",)), ("alerts", ("alerts_n",))):
            v = p.get(key)
            if isinstance(v, list):
                s.update(zip(cols, v))
            else:
                s[f"{key}_error"] = (v or {}).get("error")
        s["worker"] = p.get("worker") or {}
        s["models"] = p.get("models") or []
    except Exception as e:  # noqa: BLE001
        s["probe_error"] = f"{type(e).__name__}: {e}"[:200]
    try:
        code, body = get(stack.api_url + "/health")
        s["health"] = code == 200
        s["thresholds"] = (body or {}).get("alert_thresholds")
    except Exception:  # noqa: BLE001 — API down or frozen
        s["health"] = False
    try:
        s["services"] = {x.get("Service"): {"state": x.get("State"), "health": x.get("Health") or ""}
                         for x in stack.ps()}
    except Exception as e:  # noqa: BLE001
        s["ps_error"] = str(e)[:200]
    for k in ("bods_last", "pred_last"):
        if s.get(k):
            s[k + "_vm"] = float(to_epoch([s[k]])[0])
    return s


class Sampler(threading.Thread):
    """Samples the stack every `every` seconds in the background until stopped."""

    def __init__(self, take: Callable[[], dict], every: float = PROBE_EVERY_S):
        super().__init__(daemon=True)
        self.take, self.every = take, every
        self.samples: list[dict] = []
        self._halt = threading.Event()
        self._lock = threading.Lock()

    def run(self) -> None:
        while not self._halt.is_set():
            started = time.monotonic()
            s = self.take()
            with self._lock:
                self.samples.append(s)
            self._halt.wait(max(0.0, self.every - (time.monotonic() - started)))

    def stop(self) -> None:
        self._halt.set()
        self.join(timeout=60)

    def snapshot(self) -> list[dict]:
        with self._lock:
            return list(self.samples)

    def latest(self) -> Optional[dict]:
        with self._lock:
            return self.samples[-1] if self.samples else None


def clock_offset(samples: list[dict]) -> float:
    """Docker VM clock − host clock (median over the samples), to put database times on the
    host clock."""
    d = [s["vm_now"] - (s["t"] + s["t_after"]) / 2 for s in samples
         if s.get("vm_now") is not None and s.get("t_after") is not None]
    return statistics.median(d) if d else 0.0


def all_healthy(s: dict, services=SERVICES) -> bool:
    sv = s.get("services") or {}
    return all((sv.get(x) or {}).get("state") == "running" and (sv.get(x) or {}).get("health") == "healthy"
               for x in services)


def ready(s: Optional[dict], offset: float, now: float, fresh_s: float = READY_PREDICTION_S) -> bool:
    """Every service healthy, the API answering and a prediction stored in the last fresh_s."""
    if not s or not s.get("health") or not all_healthy(s):
        return False
    t = s.get("pred_last_vm")
    return t is not None and now - (t - offset) <= fresh_s


# --------------------------------------------------------------------------
# Measuring one scenario
# --------------------------------------------------------------------------
def recovery(samples: list[dict], t0: float, t1: float, offset: float,
             events: Optional[dict] = None, during_end: Optional[float] = None) -> dict:
    """What the samples show around a fault from t0 to t1 (host clock): recovery times from
    t1, worker states, whether data kept flowing during the fault, row counts before and
    after. With `events` (TestStack.events: every BODS fetch and prediction time, VM clock),
    the BODS and prediction times come from the database instead of the samples."""
    end = t1 if during_end is None else during_end
    before = [s for s in samples if s["t"] < t0]
    during = [s for s in samples if t0 <= s["t"] <= t1]
    after = [s for s in samples if s["t"] > t1]

    def host(s, k):
        v = s.get(k + "_vm")
        return None if v is None else v - offset

    def first_sample(cond):
        s = next((s for s in after if cond(s)), None)
        return None if s is None else round(s["t"] - t1, 1)

    def first_data(k):
        for s in after:
            t = host(s, k)
            if t is not None and t > t1:
                return round(t - t1, 1)
        return None

    def counts(s):
        return {k: s.get(k) for k in ("pred_n", "obs_n", "alerts_n", "bods_n")} if s else {}

    def from_events(key):
        """(seconds from t1 to the first time after it, any time inside the fault), or None."""
        times = (events or {}).get(key)
        if not isinstance(times, list):
            return None
        host_times = [t - offset for t in times]
        later = [t for t in host_times if t > t1]
        return (round(min(later) - t1, 1) if later else None,
                any(t0 + 1 < t <= end for t in host_times))

    states = sorted({(s.get("worker") or {}).get("state") for s in during + after[:20]} - {None})
    # The last probe before t0 can already have failed (PostgreSQL stopping): take the last
    # one that read the counts.
    last_before = next((s for s in reversed(before) if s.get("pred_n") is not None), None)
    # Same for the model list: a failed probe has no "models" key (persistence stops the stack).
    models_before = next((s["models"] for s in reversed(before) if s.get("models") is not None), None)
    last_after = next((s for s in reversed(after) if s.get("models") is not None), {})
    bods_ev, pred_ev = from_events("bods"), from_events("pred")
    return {
        "fault_s": round(t1 - t0, 1),
        "api_s": first_sample(lambda s: s.get("health")),
        "healthy_s": first_sample(all_healthy),
        "bods_s": bods_ev[0] if bods_ev else first_data("bods_last"),
        "prediction_s": pred_ev[0] if pred_ev else first_data("pred_last"),
        "bods_during": bods_ev[1] if bods_ev else any(t0 < (host(s, "bods_last") or 0) <= end for s in during),
        "predictions_during": (pred_ev[1] if pred_ev else
                               any(t0 + 1 < (host(s, "pred_last") or 0) <= end for s in during)),
        "from_database": bool(bods_ev and pred_ev),
        "api_down_samples": sum(1 for s in during if not s.get("health")),
        "worker_states": states,
        "before": counts(last_before),
        "after": counts(next((s for s in reversed(after) if s.get("pred_n") is not None), None)),
        "models_before": models_before,
        "models_after": last_after.get("models"),
        "worker_models_after": (last_after.get("worker") or {}).get("models"),
        "samples": len(before) + len(during) + len(after),
    }


def log_errors(logs: dict[str, str], since: float) -> dict[str, dict]:
    """Error lines of each service after `since` (host clock): count and a few examples."""
    out = {}
    for service, text in logs.items():
        lines = [(t, m) for t, m in validation.log_lines(text)
                 if (t is None or t >= since - 1) and ERROR_RE.search(m)]
        out[service] = {"n": len(lines), "examples": [m[:220] for _, m in lines[:5]]}
    return out


def worker_log_states(text: str, since: float) -> set[str]:
    """The worker states in its log lines after `since` (host clock): `cycle 7 api_error ...`,
    `stopped`. The ~3 s samples of worker_status.json can miss a state that lasts one cycle."""
    out = set()
    for t, m in validation.log_lines(text):
        g = WORKER_STATE_RE.search(m)
        if g and (t is None or t >= since - 1):
            out.add(g.group(1) or g.group(2))
    return out


def worker_cycles(text: str) -> list[dict]:
    """The worker's posting cycles in its log: time, cycle number, fetch → post p50 / p95."""
    out = []
    for t, m in validation.log_lines(text):
        g = WORKER_CYCLE_RE.search(m)
        if g and t is not None:
            out.append({"t": t, "cycle": int(g.group(1)), "p50": float(g.group(2)), "p95": float(g.group(3))})
    return out


@dataclass
class Scenario:
    key: str
    fault: str                      # Portuguese, for the report
    expected: str
    action: Callable[["Runner"], dict]
    check: Callable[[dict], tuple[list[str], list[str]]] = lambda res: ([], [])   # (failures, warnings)


@dataclass
class Runner:
    stack: TestStack
    sampler: Sampler
    log: Callable[[str], None] = _log
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.time
    offset: float = 0.0
    logs: dict[str, dict[str, str]] = field(default_factory=dict)

    def wait(self, cond: Callable[[], bool], timeout: float, every: float = 1.0) -> bool:
        end = self.clock() + timeout
        while self.clock() < end:
            if cond():
                return True
            self.sleep(every)
        return cond()

    def wait_ready(self, timeout: float = READY_TIMEOUT_S) -> bool:
        return self.wait(lambda: ready(self.sampler.latest(), self.offset, self.clock()), timeout, 2.0)

    def capture_logs(self, key: str, since: float) -> None:
        """Append each service's log lines since `since` to the scenario's logs (before a
        container is removed, its logs go with it)."""
        store = self.logs.setdefault(key, {})
        for s in SERVICES:
            text = self.stack.logs(s, iso(since - 2))
            old = store.get(s, "")
            store[s] = old + ("" if not old or old.endswith("\n") else "\n") + "".join(
                l + "\n" for l in text.splitlines() if l not in set(old.splitlines()))

    def run_scenario(self, sc: Scenario) -> dict:
        res: dict = {"key": sc.key, "fault": sc.fault, "expected": sc.expected}
        if not self.wait_ready():
            res.update(status="não executado", failures=["o stack não ficou pronto (saudável e a prever) "
                                                         f"em {READY_TIMEOUT_S:.0f} s"])
            return res
        start = self.clock()
        res["started_at"] = iso(start)
        self.log(f"{sc.key}: fault")
        try:
            info = sc.action(self) or {}
        except Exception as e:  # noqa: BLE001
            res.update(status="falhou", failures=[f"a falha não foi aplicada: {type(e).__name__}: {e}"])
            self.log(f"{sc.key}: the fault could not be applied: {type(e).__name__}: {e}")
            self.capture_logs(sc.key, start)
            return res
        t0, t1, undo_at = info.pop("t0"), info.pop("t1"), info.pop("undo_at", None)
        res.update(info)
        self.log(f"{sc.key}: watching the recovery")
        self.wait(lambda: self._recovered(t1), OBSERVE_MAX_S, 2.0)
        self.sleep(PROBE_EVERY_S * 2)
        self.capture_logs(sc.key, start)
        samples = [s for s in self.sampler.snapshot() if s["t"] >= start - 30]
        try:
            events = self.stack.events(start - 60 + self.offset)
        except Exception as e:  # noqa: BLE001 — fall back on the samples
            events = None
            self.log(f"{sc.key}: no database times ({type(e).__name__}: {e}); using the samples")
        res["recovery"] = recovery(samples, t0, t1, self.offset, events, undo_at)
        res["fault_from"], res["fault_to"] = iso(t0), iso(t1)
        res["errors"] = log_errors(self.logs.get(sc.key, {}), start)
        res["recovery"]["worker_states"] = sorted(
            set(res["recovery"]["worker_states"]) | worker_log_states(self.logs.get(sc.key, {}).get("worker", ""), start))
        cycles = [c for c in worker_cycles(self.logs.get(sc.key, {}).get("worker", "")) if c["t"] > t1]
        res["first_cycle_after"] = cycles[0] if cycles else None
        failures, warnings = common_check(res)
        f2, w2 = sc.check(res)
        res["failures"], res["warnings"] = failures + f2, warnings + w2
        res["status"] = "falhou" if res["failures"] else ("aviso" if res["warnings"] else "ok")
        self.log(f"{sc.key}: {res['status']}")
        return res

    def _recovered(self, t1: float) -> bool:
        """Every service healthy and both a BODS fetch and a prediction newer than t1."""
        s = self.sampler.latest()
        if not s or s["t"] <= t1 or not s.get("health") or not all_healthy(s):
            return False
        return all(s.get(k) is not None and s[k] - self.offset > t1 for k in ("pred_last_vm", "bods_last_vm"))


def common_check(res: dict) -> tuple[list[str], list[str]]:
    r = res.get("recovery") or {}
    failures = []
    if r.get("prediction_s") is None or r["prediction_s"] > RECOVERY_LIMIT_S:
        failures.append(f"sem previsão nova até {RECOVERY_LIMIT_S:.0f} s depois do fim da falha")
    if r.get("healthy_s") is None or r["healthy_s"] > HEALTHY_LIMIT_S:
        failures.append(f"nem todos os serviços saudáveis até {HEALTHY_LIMIT_S:.0f} s depois")
    return failures, []


def _counts_kept(res: dict) -> list[str]:
    r = res.get("recovery") or {}
    b, a = r.get("before") or {}, r.get("after") or {}
    out = []
    for k, label in (("pred_n", "previsões"), ("obs_n", "observações"), ("alerts_n", "alertas")):
        if b.get(k) is not None and (a.get(k) is None or a[k] < b[k]):
            out.append(f"{label}: {b.get(k)} antes, {a.get(k)} depois")
    return out


# --------------------------------------------------------------------------
# Scenarios
# --------------------------------------------------------------------------
def _timed(r: Runner, fn: Callable[[], Optional[dict]]) -> dict:
    """Run the fault; t0 and t1 are its start and end (host clock), plus what fn returns."""
    t0 = r.clock()
    extra = fn()
    return {"t0": t0, "t1": r.clock(), **(extra if isinstance(extra, dict) else {})}


def act_auth(r: Runner) -> dict:
    import requests
    cfg = r.stack.config()
    key_set = bool(((cfg.get("services") or {}).get("api", {}).get("environment") or {}).get("INTERNAL_API_KEY"))
    now = iso(time.time())
    item = {"observation_id": "t20-auth-test", "vehicle_id": "T20-AUTH", "line": "38",
            "direction": "outbound", "stop_id": "490000000T20", "recorded_at": now, "fetched_at": now,
            "eta_seconds": 60, "delay_risk": 0.01, "horizon_min": 15, "model_version": "t20-auth-test"}
    url = r.stack.api_url + "/predictions/batch"

    def post():
        no_key = requests.post(url, json={"predictions": [item]}, timeout=10).status_code
        wrong = requests.post(url, json={"predictions": [item]}, headers={"X-API-Key": "wrong-key"},
                              timeout=10).status_code
        return {"key_set": key_set, "status_no_key": no_key, "status_wrong_key": wrong}
    return _timed(r, post)


def check_auth(res: dict) -> tuple[list[str], list[str]]:
    if res.get("key_set"):
        bad = [f"{k}: HTTP {res[k]}" for k in ("status_no_key", "status_wrong_key") if res.get(k) != 401]
        return ([f"a API aceitou um envio sem a chave certa ({', '.join(bad)})"] if bad else []), []
    return [], ["INTERNAL_API_KEY vazia: a API aceita envios de qualquer cliente que chegue à porta "
                "(só 127.0.0.1 no Compose)"]


def _held(r: Runner, apply: Callable[[], object], undo: Callable[[], object], seconds: float) -> dict:
    """Apply a fault, hold it, undo it. The fault starts once it is in place (a graceful stop
    takes a few seconds). Recovery counts from the end of the undo command (t1); "during the
    fault" ends when the undo starts (undo_at), since the service may resume before the
    command returns."""
    apply()
    t0 = r.clock()
    try:
        r.sleep(seconds)
    finally:
        undo_at = r.clock()
        undo()
    return {"t0": t0, "t1": r.clock(), "undo_at": undo_at}


def act_api_stop(r: Runner, seconds: float = 60) -> dict:
    return _held(r, lambda: r.stack.run("stop", "api"), lambda: r.stack.run("start", "api"), seconds)


def act_api_pause(r: Runner, seconds: float = 40) -> dict:
    return _held(r, lambda: r.stack.run("pause", "api"), lambda: r.stack.run("unpause", "api"), seconds)


def check_worker_saw_api_error(res: dict) -> tuple[list[str], list[str]]:
    r = res.get("recovery") or {}
    if "api_error" in r.get("worker_states", []) or (res.get("errors") or {}).get("worker", {}).get("n"):
        return [], []
    return [], ["o worker não registou o erro (talvez não tivesse relatos novos durante a falha)"]


def act_worker_restart(r: Runner) -> dict:
    def f():
        r.stack.run("restart", "worker")
    return _timed(r, f)


def act_collector_exit(r: Runner) -> dict:
    before = r.stack.restart_count("collector")
    t0 = r.clock()
    r.stack.run("exec", "-T", "collector", "python", "-c",
                "import os, signal; os.kill(1, signal.SIGINT)", check=False)
    restarted = r.wait(lambda: (r.stack.restart_count("collector") or 0) > (before or 0), 60, 1.0)
    return {"t0": t0, "t1": r.clock(), "restarts_before": before,
            "restarts_after": r.stack.restart_count("collector"), "restarted_by_docker": restarted}


def check_collector_exit(res: dict) -> tuple[list[str], list[str]]:
    if not res.get("restarted_by_docker"):
        return ["o Docker não reiniciou o coletor (política restart: unless-stopped)"], []
    return [], []


def act_collector_network(r: Runner, seconds: float = 60) -> dict:
    cid = r.stack.container_id("collector")
    return _held(r, lambda: r.stack.docker("network", "disconnect", r.stack.network, cid),
                 lambda: r.stack.docker("network", "connect", "--alias", "collector", r.stack.network, cid),
                 seconds)


def check_collector_network(res: dict) -> tuple[list[str], list[str]]:
    errs = (res.get("errors") or {}).get("collector", {})
    if not errs.get("n"):
        return [], ["o coletor não registou erros de rede durante a falha"]
    return [], []


def act_db_lock(seconds: float) -> Callable[[Runner], dict]:
    def act(r: Runner) -> dict:
        out = r.stack.probe_py(LOCK_CODE.replace("__SECONDS__", repr(float(seconds))), timeout=seconds + 60)
        t1 = r.clock()
        return {"t0": t1 - out["held_s"], "t1": t1, "lock_waited_s": round(out["waited_s"], 2),
                "lock_held_s": round(out["held_s"], 1)}
    return act


def check_db_lock_short(res: dict) -> tuple[list[str], list[str]]:
    errs = res.get("errors") or {}
    n = sum(errs.get(s, {}).get("n", 0) for s in ("collector", "worker"))
    states = (res.get("recovery") or {}).get("worker_states", [])
    if n or "db_error" in states:
        return [f"erros com um bloqueio mais curto do que o busy timeout de 30 s ({n} linhas)"], []
    return [], []


def check_db_lock_long(res: dict) -> tuple[list[str], list[str]]:
    errs = res.get("errors") or {}
    if not (errs.get("collector", {}).get("n") or errs.get("worker", {}).get("n")
            or "db_error" in (res.get("recovery") or {}).get("worker_states", [])):
        return [], ["nenhum erro registado com a base de dados bloqueada 45 s"]
    return [], []


def act_config(r: Runner, value: str = "0.40") -> dict:
    s = r.sampler.latest() or {}
    original = (s.get("thresholds") or {}).get("medium")
    r.capture_logs("config", r.clock() - 5)
    t0 = r.clock()
    r.stack.up("api", extra_env={"ALERT_RISK_MEDIUM": value})
    seen_ok = r.wait(lambda: ((r.sampler.latest() or {}).get("thresholds") or {}).get("medium") == float(value),
                     120, 1.0)
    seen = ((r.sampler.latest() or {}).get("thresholds") or {}).get("medium")
    r.capture_logs("config", t0)
    r.stack.up("api")
    restored_ok = r.wait(lambda: ((r.sampler.latest() or {}).get("thresholds") or {}).get("medium") == original,
                         120, 1.0)
    return {"t0": t0, "t1": r.clock(), "setting": f"ALERT_RISK_MEDIUM={value}", "original": original,
            "seen": seen, "applied": seen_ok, "restored": restored_ok}


def check_config(res: dict) -> tuple[list[str], list[str]]:
    f = []
    if not res.get("applied"):
        f.append(f"/health não mostrou o limiar novo (viu {res.get('seen')})")
    if not res.get("restored"):
        f.append("o limiar original não voltou")
    return f, []


PG_CLIENTS = ("collector", "worker", "api")


def act_postgres_stop(r: Runner, seconds: float = 45) -> dict:
    before = {s: r.stack.restart_count(s) for s in PG_CLIENTS}
    res = _held(r, lambda: r.stack.run("stop", "postgres"),
                lambda: r.stack.run("up", "-d", "--wait", "--wait-timeout", "120", "postgres"), seconds)
    # Count the restarts once the stack has recovered (or the observation time is over).
    r.wait(lambda: r._recovered(res["t1"]), OBSERVE_MAX_S, 2.0)
    return {**res, "restarts_before": before, "restarts_after": {s: r.stack.restart_count(s) for s in PG_CLIENTS}}


def check_postgres_stop(res: dict) -> tuple[list[str], list[str]]:
    """No data lost, and the clients reconnect by themselves: no container restarts."""
    failures, warnings = [], []
    lost = _counts_kept(res)
    if lost:
        failures.append(f"dados perdidos: {'; '.join(lost)}")
    b, a = res.get("restarts_before") or {}, res.get("restarts_after") or {}
    restarted = [s for s in PG_CLIENTS if b.get(s) is not None and a.get(s) is not None and a[s] > b[s]]
    unknown = [s for s in PG_CLIENTS if b.get(s) is None or a.get(s) is None]
    if restarted:
        failures.append(f"reiniciados pelo Docker em vez de voltarem a ligar: {', '.join(restarted)}")
    if unknown:
        warnings.append(f"reinícios não medidos: {', '.join(unknown)}")
    if not (res.get("recovery") or {}).get("before"):
        warnings.append("contagens antes da falha não lidas")
    return failures, warnings


def act_persistence(r: Runner) -> dict:
    r.capture_logs("persistence", r.clock() - 5)
    t0 = r.clock()
    # The PostgreSQL probe joins the project network: remove it before down.
    if getattr(r.stack, "postgres", False):
        r.stack.docker("rm", "-f", r.stack.probe_name, check=False)
    r.stack.run("down", timeout=300)
    r.stack.up(*SERVICES)
    if getattr(r.stack, "postgres", False):
        r.stack.start_probe()
    return {"t0": t0, "t1": r.clock()}


def check_persistence(res: dict) -> tuple[list[str], list[str]]:
    """Counts kept, model files still in the volume and loaded again by the new worker."""
    r = res.get("recovery") or {}
    failures = []
    lost = _counts_kept(res)
    if lost:
        failures.append(f"dados perdidos: {'; '.join(lost)}")
    before, after = set(r.get("models_before") or []), set(r.get("models_after") or [])
    if not before or not before <= after:
        failures.append(f"modelos do volume: {len(before)} ficheiros antes, {len(before & after)} depois")
    if not r.get("worker_models_after"):
        failures.append("o worker novo não carregou os modelos")
    return failures, []


SCENARIOS = [
    Scenario("auth", "POST /predictions/batch sem `X-API-Key` e com uma chave errada",
             "401 nos dois pedidos; os envios do worker, com a chave certa, continuam", act_auth, check_auth),
    Scenario("api_stop", "API parada 60 s (`docker compose stop api`), depois `start`",
             "worker em `api_error` e coletor sem efeito; as previsões voltam sozinhas; nada perdido",
             act_api_stop, check_worker_saw_api_error),
    Scenario("api_pause", "API congelada 40 s (`docker compose pause api`): o envio do worker esgota o "
             "timeout de 10 s", "`ReadTimeout` registado, estado `api_error`, recuperação depois do `unpause`",
             act_api_pause, check_worker_saw_api_error),
    Scenario("worker_restart", "`docker compose restart worker`",
             "o primeiro ciclo envia os relatos dos últimos 300 s (latência de arranque); depois o normal",
             act_worker_restart),
    Scenario("collector_exit", "o processo do coletor termina sozinho (SIGINT ao PID 1)",
             "a política `restart: unless-stopped` reinicia-o; topologia e pedidos ao BODS retomam",
             act_collector_exit, check_collector_exit),
    Scenario("collector_network", "coletor sem rede 60 s (`docker network disconnect`), depois ligado",
             "erros de rede no log (NFR-03), o worker fica sem relatos novos; tudo retoma depois",
             act_collector_network, check_collector_network),
    Scenario("db_lock_short", "`bus_data.db` bloqueada 15 s (`BEGIN EXCLUSIVE`)",
             "absorvido pelo busy timeout de 30 s: nenhum erro", act_db_lock(15), check_db_lock_short),
    Scenario("db_lock_long", "`bus_data.db` bloqueada 45 s (`BEGIN EXCLUSIVE`)",
             "erros em quem esperar mais do que o busy timeout de 30 s (worker `db_error`; o coletor só se o "
             "pedido dele calhar no início do bloqueio); recuperação quando o bloqueio acaba",
             act_db_lock(45), check_db_lock_long),
    Scenario("postgres_stop", "PostgreSQL parado 45 s, depois arranca novamente",
             "erros de BD durante a falha (API 503); retoma de recolha e previsões sem reiniciar os "
             "clientes; contagens mantidas", act_postgres_stop, check_postgres_stop),
    Scenario("config", "API recriada com `ALERT_RISK_MEDIUM=0.40`, depois com o valor do `.env`",
             "`/health` mostra 0,40 e depois o valor original, sem mudar código (NFR-02)",
             act_config, check_config),
    Scenario("persistence", "`docker compose down` (volume mantido), depois `up -d`",
             "contagens iguais ou maiores; modelos ainda carregados sem nova cópia", act_persistence,
             check_persistence),
]
BY_KEY = {s.key: s for s in SCENARIOS}


# --------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------
def run(scenarios: list[str], project: str = PROJECT, api_port: int = API_PORT, keep: bool = False,
        reuse: bool = False, models_dir: Path = DATA_DIR / "models",
        datasets_dir: Path = DATA_DIR / "datasets", log: Callable[[str], None] = _log) -> tuple[dict, str]:
    stack = TestStack(project, api_port)
    started = time.time()
    result: dict = {"version": RESILIENCE_VERSION, "project": project, "api_url": stack.api_url,
                    "started_at": iso(started), "scenarios": [], "warnings": []}
    sampler: Optional[Sampler] = None
    runner: Optional[Runner] = None
    owned = False
    try:
        # Never tear down a pre-existing project merely because the safety check failed.
        existing = stack.exists() or any(stack.docker("volume", "inspect", name, check=False).returncode == 0
                                         for name in (stack.volume, f"{project}_postgres-data"))
        existing = existing or stack.docker("container", "inspect", stack.probe_name, check=False).returncode == 0
        existing = existing or stack.docker("network", "inspect", stack.network, check=False).returncode == 0
        if existing and not (reuse and keep):
            raise RuntimeError(f"project {project} already exists; choose a fresh iacd-test-* name or use --reuse --keep")
        env = stack.config()["services"]["collector"].get("environment") or {}
        pg = env.get("IACD_DB_BACKEND") == "postgres"
        if pg and any(k.startswith("db_lock_") for k in scenarios):
            raise ValueError("SQLite lock scenarios are not valid for PostgreSQL; use postgres_stop")
        if not pg and "postgres_stop" in scenarios:
            raise ValueError("postgres_stop requires a PostgreSQL stack")
        files = model_files(Path(models_dir), Path(datasets_dir))
        owned = True
        result["models"] = [p.name for p in files]
        log(f"starting {project} ({', '.join(SERVICES)}) on port {api_port}")
        stack.up(*SERVICES)
        stack.start_probe()
        stack.copy_models(files)
        result["images"] = {s.get("Service"): s.get("Image") for s in stack.ps()}
        sampler = Sampler(lambda: take_sample(stack))
        sampler.start()
        runner = Runner(stack, sampler, log)
        log("waiting for the first predictions (cold start)")
        t_ready = time.time()
        if not runner.wait_ready():
            raise RuntimeError(f"the test stack was not ready in {READY_TIMEOUT_S:.0f} s")
        runner.offset = clock_offset(sampler.snapshot())
        result["cold_start_s"] = round(time.time() - started, 1)
        result["ready_wait_s"] = round(time.time() - t_ready, 1)
        result["clock_offset_s"] = round(runner.offset, 3)
        for key in scenarios:
            result["scenarios"].append(runner.run_scenario(BY_KEY[key]))
            runner.offset = clock_offset(sampler.snapshot()[-100:])
    except Exception as e:  # noqa: BLE001 — report what ran, then clean up
        result["warnings"].append(f"execução interrompida: {type(e).__name__}: {e}")
        log(f"stopped: {type(e).__name__}: {e}")
    finally:
        if sampler is not None:
            sampler.stop()
            result["samples"] = len(sampler.samples)
            last = sampler.latest() or {}
            result["final"] = {"pred_n": last.get("pred_n"), "obs_n": last.get("obs_n"),
                               "alerts_n": last.get("alerts_n"), "services": last.get("services")}
        result["restarts"] = {s: stack.restart_count(s) for s in SERVICES} if owned else {}
        if owned and keep:
            log(f"kept: docker compose -p {project} down -v   (and docker rm -f {stack.probe_name})")
        elif owned:
            log(f"removing {project} and its volumes")
            stack.teardown()
        result["kept"] = keep or not owned
        result["ended_at"] = iso(time.time())
        result["duration_min"] = round((time.time() - started) / 60, 1)
    secret_values = [stack.env.get("INTERNAL_API_KEY", ""), *validation.env_secret_values()]
    return result, validation.redact(logs_text(result, runner.logs if runner else {}), secret_values)


def logs_text(result: dict, logs: dict[str, dict[str, str]]) -> str:
    out = [f"# T20 resilience logs, project {result['project']}, {result['started_at']} to "
           f"{result.get('ended_at')}: each scenario's container logs (docker compose logs --timestamps).", ""]
    for key, services in logs.items():
        out.append(f"# ===== {key} =====")
        for s, text in services.items():
            out += [f"## {key} / {s}", text.rstrip(), ""]
    return "\n".join(out)


# --------------------------------------------------------------------------
# Report (Portuguese)
# --------------------------------------------------------------------------
def _s(v) -> str:
    return "—" if v is None else f"{num(v, 0)} s"


STATUS_PT = {"ok": "OK", "aviso": "aviso", "falhou": "FALHOU", "não executado": "não executado"}


def report_markdown(r: dict) -> str:
    L: list[str] = []
    add = L.append
    when = validation._when
    add(f"# Testes de resiliência do stack (T20) — {when(r['started_at'])} UTC")
    add("")
    add(f"Gerado por `Demo/resilience.py` {r['version']} (`docs/validacao.md` §3). Horas de Londres "
        f"(iguais a UTC em dezembro).")
    add("")
    add("## Entradas")
    add("")
    add(f"- **Stack de teste:** projeto Compose `{r['project']}` (volume e rede próprios), serviços "
        f"{', '.join(f'`{s}`' for s in SERVICES)}, API em {r['api_url']}. O projeto real `iacd` não é tocado.")
    if r.get("images"):
        add(f"- **Imagens:** {', '.join(sorted(set(v for v in r['images'].values() if v)))} (as já construídas, "
            f"sem `--build`).")
    if r.get("models"):
        add(f"- **Modelos copiados para o volume:** {', '.join(f'`{m}`' for m in r['models'])}.")
    add(f"- **Duração:** {num(r.get('duration_min'), 1)} min, de {when(r['started_at'])} a "
        f"{when(r.get('ended_at'))}; arranque a frio até à primeira previsão: {_s(r.get('cold_start_s'))}. "
        f"Amostras do stack: {num(r.get('samples'))} (uma a cada ~{num(PROBE_EVERY_S, 0)} s).")
    add("- Enquanto corre, o coletor de teste é um terceiro cliente do BODS com a mesma chave.")
    add("")
    add("**Medidas, a partir do fim da falha:** *API* = `/health` responde 200; *BODS* = primeiro pedido "
        "ao BODS iniciado depois (`fetched_at`); *previsão* = primeira previsão gravada pela API depois "
        "(`predicted_at`); *saudáveis* = os três serviços `healthy` no Docker. BODS e previsão vêm das horas "
        "guardadas nas bases de dados; API e saudáveis, das amostras (resolução "
        f"~{num(PROBE_EVERY_S, 0)} s). Passa se há previsão nova em ≤ {num(RECOVERY_LIMIT_S, 0)} s e os "
        f"serviços ficam saudáveis em ≤ {num(HEALTHY_LIMIT_S, 0)} s, mais a verificação própria do cenário. "
        "O coletor pede ao BODS a cada 25 s e o worker corre a cada 10 s: uma recuperação imediata ainda "
        "pode mostrar até ~25 s no BODS e ~35 s na previsão.")
    add("")
    add("## Resumo")
    add("")
    rows = []
    for sc in r["scenarios"]:
        rec = sc.get("recovery") or {}
        rows.append([f"`{sc['key']}`", sc["fault"], _s(rec.get("fault_s")), _s(rec.get("api_s")),
                     _s(rec.get("bods_s")), _s(rec.get("prediction_s")), _s(rec.get("healthy_s")),
                     STATUS_PT.get(sc.get("status"), sc.get("status") or "—")])
    L.extend(table(["Cenário", "Falha", "Duração", "API", "BODS", "Previsão", "Saudáveis", "Resultado"],
                   rows, "llrrrrrl"))
    for sc in r["scenarios"]:
        add(f"## `{sc['key']}`: {STATUS_PT.get(sc.get('status'), sc.get('status'))}")
        add("")
        add(f"- **Falha:** {sc['fault']}" + (f" ({when(sc['fault_from'])} a {when(sc['fault_to'])[6:]})"
                                             if sc.get("fault_from") else "") + ".")
        add(f"- **Esperado:** {sc['expected']}.")
        rec = sc.get("recovery") or {}
        if rec:
            obs = [f"estados do worker vistos: {', '.join(f'`{x}`' for x in rec['worker_states']) or '—'}",
                   f"pedidos ao BODS durante a falha: {'sim' if rec['bods_during'] else 'não'}",
                   f"previsões durante a falha: {'sim' if rec['predictions_during'] else 'não'}"]
            if rec.get("api_down_samples"):
                obs.append(f"amostras com a API sem responder: {rec['api_down_samples']}")
            add(f"- **Observado:** {'; '.join(obs)}.")
            b, a = rec.get("before") or {}, rec.get("after") or {}
            if b and a:
                add(f"- **Contagens antes → depois:** previsões {num(b.get('pred_n'))} → {num(a.get('pred_n'))}, "
                    f"observações {num(b.get('obs_n'))} → {num(a.get('obs_n'))}, alertas "
                    f"{num(b.get('alerts_n'))} → {num(a.get('alerts_n'))}.")
        extra = []
        if sc["key"] == "auth":
            extra.append(f"`INTERNAL_API_KEY` {'definida (aleatória, só no stack de teste)' if sc.get('key_set') else 'vazia'}; sem chave: HTTP "
                         f"{sc.get('status_no_key')}; chave errada: HTTP {sc.get('status_wrong_key')}")
        if sc["key"] == "collector_exit":
            extra.append(f"reinícios pelo Docker: {sc.get('restarts_before')} → {sc.get('restarts_after')}")
        if sc["key"] == "postgres_stop":
            b, a = sc.get("restarts_before") or {}, sc.get("restarts_after") or {}
            extra.append("reinícios pelo Docker: " + ", ".join(
                f"{s} {b.get(s)} → {a.get(s)}" for s in PG_CLIENTS))
        if sc["key"].startswith("db_lock") and sc.get("lock_held_s") is not None:
            extra.append(f"bloqueio mantido {num(sc['lock_held_s'], 1)} s (esperou {num(sc.get('lock_waited_s'), 2)} s "
                         f"para o obter)")
        if sc["key"] == "config":
            extra.append(f"{sc.get('setting')}: `/health` mostrou {sc.get('seen')}; original "
                         f"{sc.get('original')}, reposto: {'sim' if sc.get('restored') else 'não'}")
        if sc["key"] == "persistence" and rec:
            extra.append(f"ficheiros de modelos no volume: {len(rec.get('models_before') or [])} antes, "
                         f"{len(rec.get('models_after') or [])} depois; modelos carregados pelo worker novo: "
                         f"`{rec.get('worker_models_after') or '—'}`")
        fc = sc.get("first_cycle_after")
        if fc and sc["key"] in ("worker_restart", "api_stop", "api_pause", "persistence", "collector_network"):
            extra.append(f"primeiro envio do worker depois da falha (ciclo {fc['cycle']}): fetch → envio "
                         f"p50 {_s(fc['p50'])}, p95 {_s(fc['p95'])}")
        for e in extra:
            add(f"- {e}.")
        errs = sc.get("errors") or {}
        if errs:
            add("- **Linhas de erro nos logs:** " + "; ".join(
                f"{validation.SERVICE_PT.get(s, s)} {num(v['n'])}" for s, v in sorted(errs.items())) + ".")
            for s, v in sorted(errs.items()):
                for ex in v["examples"][:2]:
                    add(f"  - {validation.SERVICE_PT.get(s, s)}: `{ex.replace('`', chr(39))}`")
        for f in sc.get("failures") or []:
            add(f"- **Falhou:** {f}.")
        for w in sc.get("warnings") or []:
            add(f"- **Aviso:** {w}.")
        add("")
    if r.get("restarts"):
        add("Reinícios automáticos dos contentores do fim (Docker `RestartCount`; o cenário `persistence` "
            "recria os contentores e começa a contagem do zero): " + ", ".join(
            f"{validation.SERVICE_PT.get(s, s)} {v}" for s, v in r["restarts"].items()) + ".")
        add("")
    if r.get("warnings"):
        add("## Avisos")
        add("")
        for w in r["warnings"]:
            add(f"- {w}")
        add("")
    add("Logs completos de cada cenário no ficheiro `_logs.txt` deste relatório.")
    return "\n".join(L).rstrip() + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--project", default=PROJECT, help=f"throwaway Compose project (default {PROJECT})")
    parser.add_argument("--api-port", type=int, default=API_PORT)
    parser.add_argument("--scenarios", default=",".join(k for k in BY_KEY if not k.startswith("db_lock_")),
                        help="comma-separated, in this order: " + ", ".join(BY_KEY))
    parser.add_argument("--keep", action="store_true", help="keep the test project and its volume")
    parser.add_argument("--reuse", action="store_true", help="use an existing test project")
    parser.add_argument("--models-dir", type=Path, default=DATA_DIR / "models")
    parser.add_argument("--out-dir", type=Path, default=DATA_DIR / "reports")
    parser.add_argument("--no-save", action="store_true", help="print the report, save nothing")
    args = parser.parse_args(argv)
    keys = [k.strip() for k in args.scenarios.split(",") if k.strip()]
    unknown = [k for k in keys if k not in BY_KEY]
    if unknown:
        parser.error(f"unknown scenarios: {', '.join(unknown)} (known: {', '.join(BY_KEY)})")
    try:
        result, logs = run(keys, args.project, args.api_port, args.keep, args.reuse, args.models_dir)
    except ValueError as e:
        parser.error(str(e))
    md = report_markdown(result)
    if args.no_save:
        sys.stdout.reconfigure(encoding="utf-8")
        print(md)
    else:
        md_path, json_path = save(result, md, args.out_dir, "resilience")
        logs_path = md_path.with_name(md_path.stem + "_logs.txt")
        logs_path.write_text(logs, encoding="utf-8")
        print(f"Report: {md_path}\nData:   {json_path}\nLogs:   {logs_path}")
    failed = [s["key"] for s in result["scenarios"] if s.get("status") in ("falhou", "não executado")]
    return 1 if failed or any(w.startswith("execução interrompida") for w in result["warnings"]) else 0


if __name__ == "__main__":
    sys.exit(main())
