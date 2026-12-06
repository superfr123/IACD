"""Testes de contrato HTTP (T14). Precisam de: pip install -r requirements-dev.txt
Se o cliente de testes do FastAPI não estiver disponível, são ignorados (skip)."""
import dataclasses, os, tempfile, unittest
from datetime import datetime
from unittest import mock

try:
    from fastapi.testclient import TestClient
    HAVE = True
except (ImportError, RuntimeError):  # RuntimeError: Starlette sem httpx2/httpx
    HAVE = False

VALID = {"observation_id": "obs-1", "vehicle_id": "LTZ1317", "line": "38",
         "direction": "inbound", "stop_id": "490000001",
         "recorded_at": "2026-12-06T18:00:00+00:00", "fetched_at": "2026-12-06T18:00:45Z",
         "eta_seconds": 420, "delay_risk": 0.9, "horizon_min": 15, "model_version": "test-1",
         "features": {"avg_speed_kmh": 5.0, "segment_delay_s": 150, "headway_ratio": 1.8}}


def _ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


@unittest.skipUnless(HAVE, "fastapi/httpx não instalados")
class ContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.mkdtemp()
        os.environ.update({"DATABASE_PATH": os.path.join(tmp, "t.db"), "USE_MOCK_DATA": "false",
                           "INTERNAL_API_KEY": "", "BUS_DATA_DB": os.path.join(tmp, "nao_existe.db"),
                           "OPENWEATHER_API_KEY": ""})
        from app import main
        cls.main = main
        cls.client = TestClient(main.app)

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

    def test_eta_conta_a_partir_do_recorded_at(self):
        body = {**VALID, "observation_id": "obs-eta", "line": "158", "vehicle_id": "ETA1"}
        self.assertEqual(self.client.post("/predictions", json=body).status_code, 201)
        p = self.client.get("/predictions", params={"line": "158"}).json()[0]
        self.assertEqual(_ts(p["recorded_at"]), _ts(VALID["recorded_at"]))
        self.assertEqual(_ts(p["fetched_at"]), _ts(VALID["fetched_at"]))
        self.assertEqual(_ts(p["expected_arrival"]), _ts("2026-12-06T18:07:00+00:00"))

    def test_post_invalido_422(self):
        for bad in ({**VALID, "delay_risk": 1.5}, {**VALID, "eta_seconds": -1},
                    {k: v for k, v in VALID.items() if k != "model_version"},
                    {k: v for k, v in VALID.items() if k != "recorded_at"},
                    {**VALID, "recorded_at": "2026-12-06T18:00:00"}):  # sem fuso
            self.assertEqual(self.client.post("/predictions", json=bad).status_code, 422)

    def test_lote_grava_tudo_e_um_alerta_por_reporte(self):
        # Dois reportes de risco alto: o primeiro com previsões para três paragens.
        preds = [{**VALID, "observation_id": "lote-a", "line": "73", "stop_id": s,
                  "eta_seconds": eta} for s, eta in (("s3", 300), ("s1", 60), ("s2", 180))]
        preds.append({**VALID, "observation_id": "lote-b", "line": "73", "stop_id": "s9"})
        r = self.client.post("/predictions/batch", json={"predictions": preds})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json(), {"stored": 4, "alerts": 2, "high": 2, "medium": 0})
        stops = {a["observation_id"]: a["stop_id"]
                 for a in self.client.get("/alerts", params={"line": "73"}).json()}
        self.assertEqual(stops["lote-a"], "s1")   # a paragem mais próxima

    def test_lote_vazio_ou_invalido_422(self):
        self.assertEqual(self.client.post("/predictions/batch",
                                          json={"predictions": []}).status_code, 422)
        bad = [{k: v for k, v in VALID.items() if k != "recorded_at"}]
        self.assertEqual(self.client.post("/predictions/batch",
                                          json={"predictions": bad}).status_code, 422)

    def test_chave_interna_obrigatoria_quando_definida(self):
        keyed = dataclasses.replace(self.main.settings, internal_api_key="segredo")
        with mock.patch.object(self.main, "settings", keyed):
            for path, body in (("/predictions", VALID),
                               ("/predictions/batch", {"predictions": [VALID]})):
                self.assertEqual(self.client.post(path, json=body).status_code, 401)
                self.assertEqual(self.client.post(path, json=body,
                                                  headers={"X-API-Key": "segredo"}).status_code, 201)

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
