"""Tests for the scripted fault tests (T20): safety, recovery measurement, checks, report.

Run from the repository root:
    python -m unittest discover -s Demo/tests -v
No Docker: the stack's samples are made up and docker commands go to a fake runner.
"""
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Demo/

import resilience  # noqa: E402
from validation import iso  # noqa: E402

T0 = 1_765_152_000.0
OFFSET = 0.4          # Docker VM clock − host clock

HEALTHY = {s: {"state": "running", "health": "healthy"} for s in resilience.SERVICES}


def sample(t, pred_last=None, bods_last=None, health=True, services=HEALTHY, state="running",
           pred_n=100, obs_n=1000, alerts_n=2):
    """A probe sample at host time t; database times given on the host clock."""
    s = {"t": t, "t_after": t + 0.5, "vm_now": t + 0.25 + OFFSET, "health": health,
         "services": services, "worker": {"state": state}, "pred_n": pred_n, "obs_n": obs_n,
         "alerts_n": alerts_n, "bods_n": 10}
    if pred_last is not None:
        s["pred_last_vm"] = pred_last + OFFSET
    if bods_last is not None:
        s["bods_last_vm"] = bods_last + OFFSET
    return s


def api_stop_samples():
    """API down from T0 to T0+60; the collector keeps fetching; predictions resume at T0+75."""
    out = [sample(T0 - 10 + 3 * i, pred_last=T0 - 12, bods_last=T0 - 15) for i in range(3)]
    for k in range(20):
        t = T0 + 3 * k
        out.append(sample(t, pred_last=T0 - 12, bods_last=T0 + 10 if k > 4 else T0 - 15, health=False,
                          services={**HEALTHY, "api": {"state": "exited", "health": ""}}, state="api_error"))
    for k in range(20):
        t = T0 + 61 + 3 * k
        healthy = t >= T0 + 95
        out.append(sample(t, pred_last=T0 + 75 if t >= T0 + 76 else T0 - 12, bods_last=T0 + 62,
                          health=t >= T0 + 64, pred_n=130 if t >= T0 + 76 else 100,
                          services=HEALTHY if healthy else {**HEALTHY, "api": {"state": "running", "health": "starting"}},
                          state="running" if t >= T0 + 76 else "api_error"))
    return out


class SafetyTest(unittest.TestCase):
    def test_refuses_the_real_project(self):
        for name in ("iacd", " IACD ", "iacd-t05", "production"):
            with self.assertRaises(ValueError):
                resilience.TestStack(name)
        stack = resilience.TestStack("iacd-test", 8001)
        self.assertEqual(stack.env["API_PORT"], "8001")
        self.assertGreaterEqual(len(stack.env["INTERNAL_API_KEY"]), 24)      # its own random key
        self.assertNotEqual(stack.env["INTERNAL_API_KEY"], resilience.TestStack().env["INTERNAL_API_KEY"])
        self.assertEqual(resilience.TestStack(internal_key="").env["INTERNAL_API_KEY"], "")
        self.assertEqual((stack.volume, stack.network), ("iacd-test_iacd-data", "iacd-test_default"))

    def test_existing_project_is_not_removed(self):
        from unittest import mock
        stack = mock.Mock()
        stack.exists.return_value = True
        stack.api_url = "http://127.0.0.1:8002"
        stack.env = {}
        with mock.patch.object(resilience, "TestStack", return_value=stack):
            result, _ = resilience.run(["postgres_stop"], log=lambda m: None)
        self.assertTrue(result["kept"])
        self.assertTrue(result["warnings"])
        stack.teardown.assert_not_called()
        stack.up.assert_not_called()

    def test_postgres_probe_uses_test_network_and_env(self):
        calls = []
        secret = "fake-test-password"
        def runner(cmd, **kw):
            calls.append((cmd, kw["env"].copy()))
            config = {"services": {"collector": {"image": "iacd/demo:t05",
                        "environment": {"IACD_DB_BACKEND": "postgres",
                            "POSTGRES_HOST": "postgres", "POSTGRES_PASSWORD": secret}}}}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(config), stderr="")
        import json
        stack = resilience.TestStack("iacd-test-postgres", 8002, runner=runner)
        stack.start_probe()
        self.assertTrue(stack.postgres)
        cmd, env = calls[-1]
        self.assertIn("iacd-test-postgres_default", cmd)
        self.assertIn("iacd/demo:t05", cmd)
        self.assertNotIn(secret, cmd)
        self.assertEqual(env["POSTGRES_PASSWORD"], secret)
        self.assertIn("postgres_stop", resilience.BY_KEY)

    def test_up_never_builds_and_restores_env(self):
        calls = []

        def runner(cmd, **kw):
            calls.append((cmd, kw["env"].get("ALERT_RISK_MEDIUM")))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        stack = resilience.TestStack(runner=runner)
        stack.up("api", extra_env={"ALERT_RISK_MEDIUM": "0.40"})
        stack.up("api")
        self.assertEqual(calls[0][0][:7], ["docker", "compose", "-p", "iacd-test", "up", "-d", "--no-build"])
        self.assertEqual([c[1] for c in calls][0], "0.40")
        self.assertNotEqual(calls[1][1], "0.40")
        self.assertNotIn("ALERT_RISK_MEDIUM", {k for k, v in stack.env.items() if v == "0.40"})

    def test_model_copy_order(self):
        calls = []

        def runner(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="{}\n", stderr="")
        stack = resilience.TestStack(runner=runner)
        stack.copy_models([Path("m/eta_1.json"), Path("m/risk_1.json"), Path("d/history_1.json"),
                           Path("m/eta_1.joblib"), Path("m/risk_1.joblib")])
        copied = [Path(c[2]).name for c in calls if c[1] == "cp"]
        self.assertEqual(copied[-2:], ["eta_1.json", "risk_1.json"])
        self.assertEqual(set(copied[:3]), {"eta_1.joblib", "risk_1.joblib", "history_1.json"})


class FakeTestStack:
    """Records the docker commands of the fault actions."""
    network = "iacd-test_default"

    def __init__(self):
        self.calls = []

    def run(self, *args, **kw):
        self.calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    def docker(self, *args, **kw):
        return self.run("docker", *args)

    def up(self, *services, extra_env=None, timeout=600):
        self.calls.append(("up", *services))

    def logs(self, service, since=None):
        return ""

    def container_id(self, service):
        return "cid-" + service

    def restart_count(self, service):
        return 0

    def probe_py(self, code, timeout=30):
        return {"waited_s": 0.01, "held_s": 15.0}


class FakeSampler:
    def latest(self):
        return None

    def snapshot(self):
        return []


class ActionTest(unittest.TestCase):
    def test_every_action_returns_its_window(self):
        stack = FakeTestStack()
        runner = resilience.Runner(stack, FakeSampler(), log=lambda m: None, sleep=lambda s: None)
        for act in (resilience.act_api_stop, resilience.act_api_pause, resilience.act_worker_restart,
                    resilience.act_collector_network, resilience.act_db_lock(15), resilience.act_persistence):
            info = act(runner)
            self.assertLessEqual(info["t0"], info["t1"], act)
        self.assertIn(("restart", "worker"), stack.calls)
        self.assertIn(("pause", "api"), stack.calls)
        self.assertIn(("docker", "network", "connect", "--alias", "collector", "iacd-test_default", "cid-collector"),
                      stack.calls)
        self.assertIn(("down",), stack.calls)
        self.assertNotIn("-v", [a for c in stack.calls for a in c])      # the volume is kept

    def test_postgres_stop_counts_restarts_after_recovery(self):
        stack, now = FakeTestStack(), [T0]

        def sleep(s):
            now[0] += s
        runner = resilience.Runner(stack, FakeSampler(), log=lambda m: None, sleep=sleep, clock=lambda: now[0])
        info = resilience.act_postgres_stop(runner)
        self.assertIn(("stop", "postgres"), stack.calls)
        self.assertEqual(info["restarts_before"], {"collector": 0, "worker": 0, "api": 0})
        self.assertEqual(info["restarts_after"], info["restarts_before"])
        self.assertLessEqual(info["t0"], info["undo_at"])
        self.assertLessEqual(info["undo_at"], info["t1"])


class RecoveryTest(unittest.TestCase):
    def test_api_stop(self):
        rec = resilience.recovery(api_stop_samples(), T0, T0 + 60, OFFSET)
        self.assertAlmostEqual(rec["fault_s"], 60.0)
        self.assertAlmostEqual(rec["api_s"], 4.0)          # first sample answering, at T0+64
        self.assertAlmostEqual(rec["prediction_s"], 15.0)  # stored at T0+75
        self.assertAlmostEqual(rec["bods_s"], 2.0)         # fetched at T0+62
        self.assertTrue(rec["bods_during"])
        self.assertFalse(rec["predictions_during"])
        self.assertIn("api_error", rec["worker_states"])
        self.assertEqual(rec["before"]["pred_n"], 100)
        self.assertEqual(rec["after"]["pred_n"], 130)
        self.assertGreaterEqual(rec["healthy_s"], 35.0)
        failures, _ = resilience.common_check({"recovery": rec})
        self.assertEqual(failures, [])

    def test_before_counts_skip_a_failed_probe(self):
        # PostgreSQL stopping: the last probe before t0 could not read the counts.
        samples = api_stop_samples()
        failed = sample(T0 - 0.5)
        for k in ("pred_n", "obs_n", "alerts_n", "bods_n"):
            del failed[k]
        failed["pred_error"] = "connection refused"
        rec = resilience.recovery(sorted(samples + [failed], key=lambda s: s["t"]), T0, T0 + 60, OFFSET)
        self.assertEqual(rec["before"]["pred_n"], 100)

    def test_models_before_skip_a_failed_last_probe(self):
        """persistence: the last probe before `down` can fail; the model list comes from the
        last probe that read it (VM rehearsal of 12 Dec: models_before None, false failure)."""
        files = ["eta_1.joblib", "eta_1.json"]
        before = [{**sample(T0 - 6), "models": files}, {"t": T0 - 1, "probe_error": "x", "health": False}]
        after = [{**sample(T0 + 70, pred_last=T0 + 68), "models": files,
                  "worker": {"state": "running", "models": "eta-1+risk-1"}}]
        rec = resilience.recovery(before + after, T0, T0 + 60, OFFSET)
        self.assertEqual(rec["models_before"], files)
        self.assertEqual(resilience.check_persistence({"recovery": rec}), ([], []))

    def test_database_times_win_over_samples(self):
        """With every fetch and prediction time (VM clock), recovery is exact to the second."""
        events = {"bods": [T0 - 15 + OFFSET, T0 + 30 + OFFSET, T0 + 61.5 + OFFSET],
                  "pred": [T0 - 12 + OFFSET, T0 + 72.25 + OFFSET]}
        rec = resilience.recovery(api_stop_samples(), T0, T0 + 60, OFFSET, events)
        self.assertTrue(rec["from_database"])
        self.assertAlmostEqual(rec["bods_s"], 1.5)
        self.assertAlmostEqual(rec["prediction_s"], 12.2)
        self.assertTrue(rec["bods_during"])
        self.assertFalse(rec["predictions_during"])
        broken = resilience.recovery(api_stop_samples(), T0, T0 + 60, OFFSET,
                                     {"bods": {"error": "database is locked"}, "pred": []})
        self.assertFalse(broken["from_database"])
        self.assertAlmostEqual(broken["bods_s"], 2.0)       # from the samples
        self.assertIsNone(broken["prediction_s"])           # no prediction after the fault

    def test_post_stored_while_undoing_is_not_during_the_fault(self):
        """`docker compose unpause` returns ~1 s after the API resumes: a buffered post stored
        then belongs after the fault, though recovery still counts from the command's end."""
        events = {"bods": [T0 + 30 + OFFSET], "pred": [T0 - 12 + OFFSET, T0 + 59.6 + OFFSET, T0 + 75 + OFFSET]}
        rec = resilience.recovery(api_stop_samples(), T0, T0 + 60, OFFSET, events, during_end=T0 + 59)
        self.assertFalse(rec["predictions_during"])
        self.assertTrue(rec["bods_during"])
        self.assertAlmostEqual(rec["prediction_s"], 15.0)
        self.assertTrue(resilience.recovery(api_stop_samples(), T0, T0 + 60, OFFSET, events)["predictions_during"])

    def test_held_fault_window(self):
        now = [T0]
        stack = FakeTestStack()

        def run(*args, **kw):
            now[0] += 2.0                       # every docker command takes 2 s
            return FakeTestStack.run(stack, *args)
        stack.run = run
        runner = resilience.Runner(stack, FakeSampler(), log=lambda m: None,
                                   sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0])
        info = resilience.act_api_pause(runner, seconds=40)
        self.assertEqual((info["t0"] - T0, info["undo_at"] - T0, info["t1"] - T0), (2.0, 42.0, 44.0))

    def test_no_recovery_fails(self):
        down = {**HEALTHY, "worker": {"state": "running", "health": "unhealthy"}}
        samples = [sample(T0 - 5, pred_last=T0 - 20)] + [
            sample(T0 + 3 * k, pred_last=T0 - 20, health=False, services=down) for k in range(60)]
        rec = resilience.recovery(samples, T0, T0 + 1, OFFSET)
        self.assertIsNone(rec["prediction_s"])
        failures, _ = resilience.common_check({"recovery": rec})
        self.assertEqual(len(failures), 2)

    def test_clock_offset_and_ready(self):
        samples = [sample(T0 + i) for i in range(5)]
        self.assertAlmostEqual(resilience.clock_offset(samples), OFFSET, places=5)
        s = sample(T0, pred_last=T0 - 30)
        self.assertTrue(resilience.ready(s, OFFSET, T0))
        self.assertFalse(resilience.ready(s, OFFSET, T0 + 100))           # no fresh prediction
        self.assertFalse(resilience.ready({**s, "health": False}, OFFSET, T0))
        self.assertFalse(resilience.ready({**s, "services": {**HEALTHY, "worker": {"state": "running",
                                                                                   "health": "starting"}}},
                                          OFFSET, T0))


class LogTest(unittest.TestCase):
    WORKER = ("2025-12-08T00:00:05.1Z 2025-12-08T00:00:05Z cycle 7 api_error 0.1 s: 3 new reports of 9 trips, "
              "40 predictions | PostError: ConnectionError: refused\n"
              "2025-12-08T00:01:20.1Z 2025-12-08T00:01:20Z cycle 1 running 0.3 s: 9 new reports of 9 trips, "
              "90 predictions posted (alerts: 0 high, 0 medium); fetch → post p50 45 s, p95 95 s\n"
              "2025-12-08T00:01:30.1Z 2025-12-08T00:01:30Z cycle 2 running 0.1 s: 1 new reports of 9 trips, "
              "9 predictions posted (alerts: 0 high, 0 medium); fetch → post p50 3 s, p95 3 s\n")

    def test_errors_and_cycles(self):
        errs = resilience.log_errors({"worker": self.WORKER, "api": ""}, T0)
        self.assertEqual(errs["worker"]["n"], 1)
        self.assertEqual(errs["api"]["n"], 0)
        later = resilience.log_errors({"worker": self.WORKER}, T0 + 60)
        self.assertEqual(later["worker"]["n"], 0)
        cycles = resilience.worker_cycles(self.WORKER)
        self.assertEqual([(c["cycle"], c["p95"]) for c in cycles], [(1, 95.0), (2, 3.0)])

    def test_worker_states_from_the_log(self):
        """A one-cycle api_error between two ~3 s samples still shows, from the log."""
        text = self.WORKER + "2025-12-08T00:01:40.1Z 2025-12-08T00:01:40Z stopped\n"
        self.assertEqual(resilience.worker_log_states(text, T0), {"api_error", "running", "stopped"})
        self.assertEqual(resilience.worker_log_states(text, T0 + 60), {"running", "stopped"})


class CheckTest(unittest.TestCase):
    def test_auth(self):
        self.assertEqual(resilience.check_auth({"key_set": True, "status_no_key": 401, "status_wrong_key": 401}),
                         ([], []))
        f, _ = resilience.check_auth({"key_set": True, "status_no_key": 201, "status_wrong_key": 401})
        self.assertEqual(len(f), 1)
        f, w = resilience.check_auth({"key_set": False, "status_no_key": 201, "status_wrong_key": 201})
        self.assertEqual((f, len(w)), ([], 1))

    def test_persistence_counts_and_models(self):
        models = {"models_before": ["eta_1.json", "eta_1.joblib"], "models_after": ["eta_1.joblib", "eta_1.json"],
                  "worker_models_after": "eta-t12.1-1+risk-t13.1-1"}
        ok = {"recovery": {"before": {"pred_n": 10, "obs_n": 50, "alerts_n": 1},
                           "after": {"pred_n": 12, "obs_n": 70, "alerts_n": 1}, **models}}
        self.assertEqual(resilience.check_persistence(ok), ([], []))
        lost = {"recovery": {"before": {"pred_n": 10, "obs_n": 50, "alerts_n": 1},
                             "after": {"pred_n": 0, "obs_n": 70, "alerts_n": 1}, **models}}
        f, _ = resilience.check_persistence(lost)
        self.assertEqual(len(f), 1)
        self.assertIn("previsões: 10 antes, 0 depois", f[0])
        gone = {"recovery": {**ok["recovery"], "models_after": [], "worker_models_after": None}}
        f, _ = resilience.check_persistence(gone)
        self.assertEqual(f, ["modelos do volume: 2 ficheiros antes, 0 depois", "o worker novo não carregou os modelos"])

    def test_db_locks(self):
        quiet = {"errors": {"collector": {"n": 0}, "worker": {"n": 0}}, "recovery": {"worker_states": ["running"]}}
        self.assertEqual(resilience.check_db_lock_short(quiet), ([], []))
        noisy = {"errors": {"collector": {"n": 1}, "worker": {"n": 0}}, "recovery": {"worker_states": ["running"]}}
        self.assertEqual(len(resilience.check_db_lock_short(noisy)[0]), 1)
        self.assertEqual(resilience.check_db_lock_long(noisy), ([], []))
        self.assertEqual(len(resilience.check_db_lock_long(quiet)[1]), 1)

    def test_config_and_collector(self):
        self.assertEqual(resilience.check_config({"applied": True, "restored": True}), ([], []))
        self.assertEqual(len(resilience.check_config({"applied": False, "restored": True, "seen": 0.5})[0]), 1)
        self.assertEqual(len(resilience.check_collector_exit({"restarted_by_docker": False})[0]), 1)
        self.assertEqual(len(resilience.check_collector_network({"errors": {"collector": {"n": 0}}})[1]), 1)

    def test_postgres_stop(self):
        counts = {"before": {"pred_n": 10, "obs_n": 50, "alerts_n": 1},
                  "after": {"pred_n": 12, "obs_n": 70, "alerts_n": 1}}
        zero = {"collector": 0, "worker": 0, "api": 0}
        ok = {"recovery": counts, "restarts_before": zero, "restarts_after": zero}
        self.assertEqual(resilience.check_postgres_stop(ok), ([], []))
        lost = {**ok, "recovery": {**counts, "after": {**counts["after"], "obs_n": 40}}}
        self.assertIn("observações: 50 antes, 40 depois", resilience.check_postgres_stop(lost)[0][0])
        restarted = {**ok, "restarts_after": {**zero, "worker": 1}}
        self.assertEqual(resilience.check_postgres_stop(restarted)[0],
                         ["reiniciados pelo Docker em vez de voltarem a ligar: worker"])
        blind = {"recovery": {"after": counts["after"]}, "restarts_before": {}, "restarts_after": zero}
        f, w = resilience.check_postgres_stop(blind)
        self.assertEqual((f, len(w)), ([], 2))


class ReportTest(unittest.TestCase):
    def test_markdown(self):
        rec = resilience.recovery(api_stop_samples(), T0, T0 + 60, OFFSET)
        sc = {"key": "api_stop", "fault": "API parada 60 s", "expected": "recupera", "status": "ok",
              "recovery": rec, "fault_from": iso(T0), "fault_to": iso(T0 + 60), "failures": [], "warnings": [],
              "errors": {"worker": {"n": 1, "examples": ["cycle 7 api_error | PostError: `x`"]}},
              "first_cycle_after": {"t": T0 + 75, "cycle": 1, "p50": 45.0, "p95": 95.0}}
        r = {"version": "t20.2", "project": "iacd-test", "api_url": "http://127.0.0.1:8001",
             "started_at": iso(T0 - 600), "ended_at": iso(T0 + 600), "duration_min": 20.0,
             "cold_start_s": 150.0, "samples": 400, "models": ["eta_1.joblib"], "scenarios": [sc],
             "restarts": {"collector": 1, "api": 0, "worker": 0}, "warnings": []}
        md = resilience.report_markdown(r)
        self.assertIn("| `api_stop` | API parada 60 s | 60 s | 4 s |", md)
        self.assertIn("primeiro envio do worker depois da falha (ciclo 1): fetch → envio p50 45 s, p95 95 s", md)
        self.assertIn("worker 1", md)


if __name__ == "__main__":
    unittest.main()
