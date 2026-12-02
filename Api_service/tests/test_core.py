import os, tempfile, unittest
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

    def test_limiares_vem_da_config(self):
        os.environ["ALERT_RISK_HIGH"] = "0.95"
        try:
            self.assertEqual(alerts.evaluate(load_settings(), 0.9, {})[0], "medium")
        finally:
            del os.environ["ALERT_RISK_HIGH"]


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
        self.f = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.repo = Repository(self.f.name)

    def tearDown(self):
        os.unlink(self.f.name)

    def test_rastreabilidade_fr07(self):
        p = seed.generate(1)[0]
        self.repo.add_prediction(p)
        got = self.repo.list_predictions()[0]
        for k in ("observation_id", "predicted_at", "model_version", "freshness_s"):
            self.assertIn(k, got)
        self.assertTrue(got["is_mock"])

    def test_filtro_linha_e_alertas(self):
        for p in seed.generate(2): self.repo.add_prediction(p)
        self.assertTrue(all(x["line"] == "73" for x in self.repo.list_predictions("73")))
        self.repo.add_alert({"line": "38", "stop_id": "x", "level": "high", "risk": .9,
                             "reasons": ["Atraso"], "observation_id": "o", "model_version": "v"})
        self.assertEqual(self.repo.list_alerts("38")[0]["reasons"], ["Atraso"])
        self.assertEqual(self.repo.list_alerts("73"), [])


if __name__ == "__main__":
    unittest.main()
