import unittest
from datetime import datetime, timezone
from app import status

NOW = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)


def pred(line, veh, stop, risk, mock=False, fresh=10.0):
    return {"line": line, "vehicle_id": veh, "stop_id": stop, "delay_risk": risk,
            "predicted_at": NOW, "freshness_s": fresh, "is_mock": mock}


class StatusTests(unittest.TestCase):
    def test_ordem_numerica_de_linhas(self):
        vs = [{"line": "158"}, {"line": "38"}, {"line": "73"}]
        self.assertEqual(status.known_lines([], [], vs), ["38", "73", "158"])

    def test_agregacao(self):
        preds = [pred("38", "A", "s1", 0.2), pred("38", "B", "s1", 0.8), pred("73", "C", "s2", 0.5)]
        al = [{"line": "38", "level": "high"}, {"line": "38", "level": "medium"}]
        vs = [{"line": "38"}, {"line": "38"}, {"line": "73"}]
        s = status.build_line_status("38", preds, al, vs)
        self.assertEqual(s["vehicles_active"], 2)
        self.assertEqual(s["predictions"]["count"], 2)
        self.assertEqual(s["predictions"]["avg_risk"], 0.5)
        self.assertEqual(s["predictions"]["max_risk"], 0.8)
        self.assertEqual(s["alerts"], {"open": 2, "high": 1, "medium": 1})

    def test_so_ultima_previsao_por_veiculo_e_paragem(self):
        preds = [pred("38", "A", "s1", 0.9, fresh=5), pred("38", "A", "s1", 0.1, fresh=500)]
        s = status.build_line_status("38", preds, [], [])
        self.assertEqual(s["predictions"]["count"], 1)
        self.assertEqual(s["predictions"]["max_risk"], 0.9)  # a mais recente

    def test_linha_so_com_autocarros_reais(self):
        s = status.build_line_status("158", [], [], [{"line": "158"}])
        self.assertEqual(s["vehicles_active"], 1)
        self.assertIsNone(s["predictions"]["avg_risk"])
        self.assertFalse(s["uses_mock_data"])

    def test_flag_mock(self):
        s = status.build_line_status("38", [pred("38", "A", "s", 0.1, mock=True)], [], [])
        self.assertTrue(s["uses_mock_data"])


if __name__ == "__main__":
    unittest.main()
