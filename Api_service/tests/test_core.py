import os, sqlite3, tempfile, unittest
from datetime import timedelta
from unittest import mock
from app.config import load_settings
from app import alerts, seed
from app.repository import Repository
from app.weather import WeatherService, parse_openweather

S = load_settings()


class AlertTests(unittest.TestCase):
    def test_sem_alerta_abaixo_do_limiar(self):
        self.assertIsNone(alerts.evaluate(S, 0.3, {}))

    def test_niveis(self):
        self.assertEqual(alerts.evaluate(S, 0.6, {})[0], "medium")
        self.assertEqual(alerts.evaluate(S, 0.9, {})[0], "high")

    def test_motivos_explicativos(self):
        _, r = alerts.evaluate(S, 0.9, {"avg_speed_kmh": 5, "segment_delay_s": 120,
                                        "headway_ratio": 2.0},
                               {"status": "ok", "precipitation_mm_h": 4, "visibility_m": 500})
        txt = " ".join(r)
        for k in ("Velocidade", "segmento", "Intervalo", "Chuva", "Visibilidade"):
            self.assertIn(k, txt)

    def test_atraso_pequeno_nao_e_motivo(self):
        _, r = alerts.evaluate(S, 0.9, {"segment_delay_s": 8})
        self.assertNotIn("segmento", " ".join(r))
        _, r = alerts.evaluate(S, 0.9, {"segment_delay_s": 120})
        self.assertIn("segmento", " ".join(r))

    def test_meteo_indisponivel_nao_quebra(self):
        res = alerts.evaluate(S, 0.8, {}, {"status": "unavailable"})
        self.assertEqual(res[0], "high")

    def test_histerese_ao_fechar(self):
        self.assertFalse(alerts.should_close(S, 0.46))    # 0,50 − 0,05 = 0,45
        self.assertTrue(alerts.should_close(S, 0.44))

    def test_limiares_vem_da_config(self):
        os.environ["ALERT_RISK_HIGH"] = "0.95"
        try:
            self.assertEqual(alerts.evaluate(load_settings(), 0.9, {})[0], "medium")
        finally:
            del os.environ["ALERT_RISK_HIGH"]


class ConfigTests(unittest.TestCase):
    def test_staleness_por_omissao_igual_ao_contrato(self):
        env = {k: v for k, v in os.environ.items() if k != "VEHICLE_MAX_STALENESS_S"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(load_settings().vehicle_max_staleness_s, 300)


class WeatherTests(unittest.TestCase):
    def mk(self, fetch, t, key="k", ttl=600, quota=60):
        return WeatherService(key, 51.5, -0.12, ttl, quota, fetch=fetch, clock=lambda: t[0])

    def test_parse(self):
        r = parse_openweather({"rain": {"1h": 1.2}, "snow": {"1h": 0.3}, "visibility": 8000})
        self.assertAlmostEqual(r["precipitation_mm_h"], 1.5)
        self.assertEqual(r["visibility_m"], 8000)

    def test_sem_chave_desativada(self):
        self.assertEqual(self.mk(lambda u: {}, [0], key="").current()["status"], "disabled")

    def test_cache_evita_chamadas(self):
        n, t = [0], [1000.0]
        def f(u): n[0] += 1; return {"visibility": 9000}
        w = self.mk(f, t); w.current(); t[0] += 100; w.current()
        self.assertEqual(n[0], 1)
        t[0] += 700; w.current()
        self.assertEqual(n[0], 2)

    def test_fallback_stale_em_falha(self):
        t = [1000.0]; ok = [True]
        def f(u):
            if ok[0]: return {"visibility": 9000}
            raise OSError("timeout")
        w = self.mk(f, t); w.current(); ok[0] = False; t[0] += 700
        r = w.current()
        self.assertEqual(r["status"], "stale"); self.assertEqual(r["visibility_m"], 9000)

    def test_falha_sem_cache_unavailable(self):
        def f(u): raise OSError()
        self.assertEqual(self.mk(f, [0]).current()["status"], "unavailable")

    def test_quota_respeitada(self):
        n, t = [0], [1000.0]
        def f(u): n[0] += 1; return {"visibility": 1}
        w = self.mk(f, t, ttl=0, quota=3)
        for _ in range(10): w.current(); t[0] += 1
        self.assertEqual(n[0], 3)


class RepoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "p.db")
        self.repo = Repository(self.path)

    def tearDown(self):
        self.repo.close()   # no Windows não se apaga um ficheiro SQLite ainda aberto
        self.tmp.cleanup()

    def test_rastreabilidade_fr07(self):
        p = seed.generate(1)[0]
        self.repo.add_prediction(p)
        got = self.repo.list_predictions()[0]
        for k in ("observation_id", "predicted_at", "model_version", "freshness_s",
                  "recorded_at", "fetched_at", "expected_arrival"):
            self.assertIn(k, got)
        self.assertTrue(got["is_mock"])
        self.assertEqual(got["recorded_at"], p["recorded_at"])
        self.assertEqual(got["expected_arrival"],
                         p["recorded_at"] + timedelta(seconds=p["eta_seconds"]))

    def test_lote_numa_transacao(self):
        self.repo.add_predictions(seed.generate(2))
        self.assertEqual(self.repo.count_predictions(), 6)

    def test_bd_antiga_ganha_colunas_novas(self):
        # Ficheiro criado antes da T14, sem recorded_at nem fetched_at.
        self.repo.close()
        old = os.path.join(self.tmp.name, "antiga.db")
        db = sqlite3.connect(old)
        db.execute("CREATE TABLE predictions (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                   " observation_id TEXT NOT NULL, vehicle_id TEXT NOT NULL, line TEXT NOT NULL,"
                   " direction TEXT, stop_id TEXT NOT NULL, eta_seconds REAL NOT NULL,"
                   " delay_risk REAL NOT NULL, horizon_min INTEGER NOT NULL,"
                   " model_version TEXT NOT NULL, features TEXT NOT NULL,"
                   " is_mock INTEGER NOT NULL DEFAULT 0, predicted_at TEXT NOT NULL)")
        db.execute("INSERT INTO predictions (observation_id, vehicle_id, line, stop_id,"
                   " eta_seconds, delay_risk, horizon_min, model_version, features,"
                   " predicted_at) VALUES ('o', 'v', '38', 's', 60, 0.1, 15, 'm', '{}',"
                   " '2026-12-01T10:00:00+00:00')")
        db.commit()
        db.close()
        self.repo = Repository(old)
        got = self.repo.list_predictions()[0]
        self.assertIsNone(got["recorded_at"])
        self.assertIsNone(got["expected_arrival"])
        self.repo.add_prediction(seed.generate(1)[0])
        self.assertIsNotNone(self.repo.list_predictions()[0]["recorded_at"])

    def _alerta(self, vehicle="V1", **kw):
        return self.repo.add_alert({"line": "38", "stop_id": "s", "level": "high", "risk": .9,
                                    "reasons": ["r"], "observation_id": "o", "model_version": "m",
                                    "vehicle_id": vehicle, **kw})

    def _envelhecer(self, table, column, value):
        with self.repo._lock:
            self.repo._db.execute(f"UPDATE {table} SET {column} = ?", (value,))
            self.repo._db.commit()

    def test_alerta_aberto_atualizado_fechado(self):
        aid = self._alerta()
        self.assertEqual(self.repo.open_alert("V1")["id"], aid)
        self.assertIsNone(self.repo.open_alert("V2"))
        self.repo.update_alert(aid, {"line": "38", "stop_id": "s2", "level": "medium", "risk": .6,
                                     "reasons": ["x"], "observation_id": "o2", "model_version": "m"})
        a = self.repo.open_alert("V1")
        self.assertEqual((a["level"], a["stop_id"], a["observation_id"]), ("medium", "s2", "o2"))
        self.assertGreaterEqual(a["updated_at"], a["created_at"])
        self.repo.close_alert(aid)
        self.assertIsNone(self.repo.open_alert("V1"))
        self.assertEqual([x["status"] for x in self.repo.list_alerts(status="all")], ["closed"])
        self.assertIsNotNone(self.repo.list_alerts(status="closed")[0]["closed_at"])

    def test_expiram_so_os_reais(self):
        self._alerta("V1")
        self._alerta("MOCK1", is_mock=True)
        self._envelhecer("alerts", "updated_at", "2026-01-01T00:00:00+00:00")
        self.assertEqual(self.repo.expire_alerts(300), 1)
        self.assertEqual([a["vehicle_id"] for a in self.repo.list_alerts()], ["MOCK1"])
        self.assertEqual(self.repo.list_alerts(status="expired")[0]["vehicle_id"], "V1")

    def test_ultima_previsao_por_autocarro_e_retencao(self):
        p = {k: v for k, v in seed.generate(1)[0].items() if k != "is_mock"}
        self.repo.add_predictions([{**p, "vehicle_id": "A", "observation_id": "1", "stop_id": "x"},
                                   {**p, "vehicle_id": "A", "observation_id": "1", "stop_id": "y"}])
        self._envelhecer("predictions", "predicted_at", "2026-01-01T00:00:00+00:00")
        self.assertEqual(self.repo.latest_predictions(max_age_s=300), [])     # tudo antigo
        self.repo.add_predictions([{**p, "vehicle_id": "A", "observation_id": "2", "stop_id": "y"},
                                   {**p, "vehicle_id": "B", "observation_id": "3", "stop_id": "z"}])
        got = self.repo.latest_predictions(max_age_s=300)
        self.assertEqual(sorted((x["vehicle_id"], x["observation_id"]) for x in got),
                         [("A", "2"), ("B", "3")])
        self.assertEqual(self.repo.prune_predictions(24), 2)
        self.assertEqual(self.repo.count_predictions(), 2)
        mock_p = seed.generate(1)[0]                                    # fictícias não envelhecem
        self.repo.add_prediction(mock_p)
        self._envelhecer("predictions", "predicted_at", "2026-01-01T00:00:00+00:00")
        self.assertEqual([x["vehicle_id"] for x in self.repo.latest_predictions(max_age_s=300)],
                         [mock_p["vehicle_id"]])
        self.assertEqual(self.repo.prune_predictions(24), 2)

    def test_bd_antiga_alertas_ganham_colunas(self):
        self.repo.close()
        old = os.path.join(self.tmp.name, "alertas.db")
        db = sqlite3.connect(old)
        db.execute("CREATE TABLE alerts (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                   " created_at TEXT NOT NULL, line TEXT NOT NULL, stop_id TEXT NOT NULL,"
                   " level TEXT NOT NULL, risk REAL NOT NULL, reasons TEXT NOT NULL,"
                   " observation_id TEXT NOT NULL, model_version TEXT NOT NULL,"
                   " status TEXT NOT NULL DEFAULT 'open', is_mock INTEGER NOT NULL DEFAULT 0)")
        db.execute("INSERT INTO alerts (created_at, line, stop_id, level, risk, reasons,"
                   " observation_id, model_version) VALUES ('2026-12-01T10:00:00+00:00', '38',"
                   " 's', 'high', 0.9, '[]', 'o', 'm')")
        db.commit()
        db.close()
        self.repo = Repository(old)
        a = self.repo.list_alerts()[0]
        self.assertIsNone(a["vehicle_id"])
        self.assertEqual(self.repo.expire_alerts(300), 1)     # usa created_at sem updated_at

    def test_filtro_linha_e_alertas(self):
        for p in seed.generate(2): self.repo.add_prediction(p)
        self.assertTrue(all(x["line"] == "73" for x in self.repo.list_predictions("73")))
        self.repo.add_alert({"line": "38", "stop_id": "x", "level": "high", "risk": .9,
                             "reasons": ["Atraso"], "observation_id": "o", "model_version": "v"})
        self.assertEqual(self.repo.list_alerts("38")[0]["reasons"], ["Atraso"])
        self.assertEqual(self.repo.list_alerts("73"), [])


if __name__ == "__main__":
    unittest.main()
