"""Testes de contrato HTTP (T14). Precisam de: pip install -r requirements-dev.txt
Se fastapi/httpx não estiverem instalados, são ignorados (skip)."""
import os, tempfile, unittest

try:
    import fastapi, httpx  # noqa: F401
    HAVE = True
except ImportError:
    HAVE = False

VALID = {"observation_id": "obs-1", "vehicle_id": "LTZ1317", "line": "38", "direction": "2",
         "stop_id": "490000001", "eta_seconds": 420, "delay_risk": 0.9, "horizon_min": 15,
         "model_version": "test-1",
         "features": {"avg_speed_kmh": 5.0, "segment_delay_s": 150, "headway_ratio": 1.8}}


@unittest.skipUnless(HAVE, "fastapi/httpx não instalados")
class ContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.mkdtemp()
        os.environ.update({"DATABASE_PATH": os.path.join(tmp, "t.db"), "USE_MOCK_DATA": "false",
                           "INTERNAL_API_KEY": "", "BUS_DATA_DB": os.path.join(tmp, "nao_existe.db"),
                           "OPENWEATHER_API_KEY": ""})
        from fastapi.testclient import TestClient
        from app.main import app
        cls.client = TestClient(app)

    def test_health(self):
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(set(r.json()), {"status", "predictions", "mock_mode", "collector_db_found"})

    def test_post_valido_gera_alerta_e_fica_consultavel(self):
        r = self.client.post("/predictions", json=VALID)
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json(), {"stored": True, "alert": "high"})
        p = self.client.get("/predictions", params={"line": "38"}).json()[0]
        for k in ("observation_id", "model_version", "predicted_at", "freshness_s", "delay_risk"):
            self.assertIn(k, p)
        a = self.client.get("/alerts", params={"line": "38"}).json()[0]
        self.assertEqual(a["level"], "high")
        self.assertTrue(a["reasons"])

    def test_post_invalido_422(self):
        for bad in ({**VALID, "delay_risk": 1.5}, {**VALID, "eta_seconds": -1},
                    {k: v for k, v in VALID.items() if k != "model_version"}):
            self.assertEqual(self.client.post("/predictions", json=bad).status_code, 422)

    def test_estado_por_linha(self):
        self.client.post("/predictions", json={**VALID, "line": "73", "vehicle_id": "X"})
        r = self.client.get("/lines/73/status")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["predictions"]["count"], 1)
        self.assertIn("73", [l["line"] for l in self.client.get("/lines").json()])

    def test_linha_desconhecida_404(self):
        self.assertEqual(self.client.get("/lines/999/status").status_code, 404)

    def test_weather_sem_chave_desativada(self):
        self.assertEqual(self.client.get("/weather").json()["status"], "disabled")

    def test_vehicles_sem_bd_devolve_lista_vazia(self):
        self.assertEqual(self.client.get("/vehicles").json(), [])


if __name__ == "__main__":
    unittest.main()
