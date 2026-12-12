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
        self.assertEqual(set(r.json()), {"status", "predictions", "mock_mode", "collector_db_found",
                                         "alert_thresholds"})
        self.assertEqual(r.json()["alert_thresholds"], {"medium": 0.5, "high": 0.75})

    def test_bd_indisponivel_503(self):
        # T05: com a BD em baixo, /health e os outros endpoints respondem 503, sem traceback.
        import sqlite3
        down = sqlite3.OperationalError("connection refused")
        with mock.patch.object(self.main.repo, "count_predictions", side_effect=down):
            r = self.client.get("/health")
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["status"], "db_unavailable")
        self.assertIsNone(r.json()["predictions"])
        self.assertIn("alert_thresholds", r.json())
        with mock.patch.object(self.main.repo, "list_predictions", side_effect=down):
            r = self.client.get("/predictions")
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json(), {"detail": "base de dados indisponível"})
        self.assertEqual(self.client.get("/health").status_code, 200)  # recupera sozinha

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
        # Dois reportes de risco alto de dois autocarros: o primeiro com três paragens.
        preds = [{**VALID, "observation_id": "lote-a", "vehicle_id": "LA", "line": "73",
                  "stop_id": s, "eta_seconds": eta}
                 for s, eta in (("s3", 300), ("s1", 60), ("s2", 180))]
        preds.append({**VALID, "observation_id": "lote-b", "vehicle_id": "LB", "line": "73",
                      "stop_id": "s9"})
        r = self.client.post("/predictions/batch", json={"predictions": preds})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json(), {"stored": 4, "alerts": 2, "high": 2, "medium": 0,
                                    "opened": 2, "closed": 0})
        stops = {a["observation_id"]: a["stop_id"]
                 for a in self.client.get("/alerts", params={"line": "73"}).json()}
        self.assertEqual(stops["lote-a"], "s1")   # a paragem mais próxima

    def _ciclo(self, obs, risk, vehicle="CV1", line="C1"):
        body = {"predictions": [{**VALID, "observation_id": obs, "vehicle_id": vehicle,
                                 "line": line, "delay_risk": risk}]}
        r = self.client.post("/predictions/batch", json=body)
        self.assertEqual(r.status_code, 201)
        return r.json()

    def _abertos(self, line):
        return self.client.get("/alerts", params={"line": line}).json()

    def test_ciclo_de_vida_um_alerta_por_autocarro(self):
        self.assertEqual(self._ciclo("c1", 0.9)["opened"], 1)
        r = self._ciclo("c2", 0.6)                    # ciclo seguinte: atualiza, não duplica
        self.assertEqual((r["opened"], r["alerts"], r["medium"]), (0, 1, 1))
        [a] = self._abertos("C1")
        self.assertEqual((a["vehicle_id"], a["level"], a["observation_id"]), ("CV1", "medium", "c2"))
        self.assertGreaterEqual(_ts(a["updated_at"]), _ts(a["created_at"]))
        r = self._ciclo("c3", 0.48)                   # entre 0,45 e 0,50: fica aberto
        self.assertEqual((r["alerts"], r["medium"], r["opened"], r["closed"]), (1, 1, 0, 0))
        self.assertEqual(len(self._abertos("C1")), 1)
        self.assertEqual(self._ciclo("c4", 0.3)["closed"], 1)
        self.assertEqual(self._abertos("C1"), [])
        [closed] = self.client.get("/alerts", params={"line": "C1", "status": "closed"}).json()
        self.assertEqual((closed["status"], closed["observation_id"]), ("closed", "c2"))
        self.assertIsNotNone(closed["closed_at"])
        self.assertEqual(self._ciclo("c5", 0.8)["opened"], 1)   # volta a subir: alerta novo
        self.assertEqual(len(self.client.get("/alerts", params={"line": "C1", "status": "all"}).json()), 2)

    def test_alerta_na_histerese_nao_expira(self):
        # Risco entre 0,45 e 0,50 durante mais de ALERT_EXPIRE_S: o autocarro continua a ser
        # previsto, por isso o alerta fica aberto (só o updated_at avança).
        self._ciclo("h1", 0.9, vehicle="HV1", line="H1")
        with self.main.repo._lock:
            self.main.repo._db.execute("UPDATE alerts SET updated_at = '2026-01-01T00:00:00+00:00'"
                                       " WHERE vehicle_id = 'HV1'")
            self.main.repo._db.commit()
        r = self._ciclo("h2", 0.47, vehicle="HV1", line="H1")
        self.assertEqual((r["alerts"], r["high"], r["opened"], r["closed"]), (1, 1, 0, 0))
        [a] = self._abertos("H1")
        self.assertEqual((a["level"], a["observation_id"]), ("high", "h1"))   # o resto fica
        self.assertGreater(_ts(a["updated_at"]), _ts("2026-01-01T00:00:00+00:00"))
        self.assertEqual(self.client.get("/alerts", params={"line": "H1", "status": "expired"}).json(), [])

    def test_alerta_sem_atualizacao_expira(self):
        self._ciclo("e1", 0.9, vehicle="EV1", line="E1")
        with self.main.repo._lock:
            self.main.repo._db.execute("UPDATE alerts SET updated_at = '2026-01-01T00:00:00+00:00'"
                                       " WHERE vehicle_id = 'EV1'")
            self.main.repo._db.commit()
        self.assertEqual(self._abertos("E1"), [])
        [a] = self.client.get("/alerts", params={"line": "E1", "status": "expired"}).json()
        self.assertEqual(a["status"], "expired")
        self.assertEqual(self.client.get("/alerts", params={"status": "x"}).status_code, 422)

    def test_previsoes_mais_recentes_por_autocarro(self):
        def lote(obs, vehicle, stops):
            ps = [{**VALID, "observation_id": obs, "vehicle_id": vehicle, "line": "LT",
                   "stop_id": s, "eta_seconds": eta, "delay_risk": 0.1} for s, eta in stops]
            self.assertEqual(self.client.post("/predictions/batch",
                                              json={"predictions": ps}).status_code, 201)
        lote("lt-1", "LT1", [("a", 60), ("b", 200)])
        lote("lt-2", "LT1", [("b", 120)])              # novo reporte do mesmo autocarro
        lote("lt-3", "LT2", [("c", 300), ("d", 30)])
        got = self.client.get("/predictions/latest", params={"line": "LT"}).json()
        self.assertEqual([(p["vehicle_id"], p["observation_id"], p["stop_id"]) for p in got],
                         [("LT1", "lt-2", "b"), ("LT2", "lt-3", "d"), ("LT2", "lt-3", "c")])
        status = self.client.get("/lines/LT/status").json()
        self.assertEqual(status["predictions"]["count"], 3)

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
