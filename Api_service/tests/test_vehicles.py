import os, sqlite3, tempfile, unittest
from app import vehicles

# Mesmas colunas de vehicle_observations em Demo/collector.py
DDL = """CREATE TABLE vehicle_observations (id INTEGER PRIMARY KEY AUTOINCREMENT,
 fetched_at TEXT NOT NULL, recorded_at TEXT, line_ref TEXT, published_line_name TEXT,
 vehicle_ref TEXT, operator_ref TEXT, direction_ref TEXT, destination_name TEXT,
 bearing REAL, latitude REAL, longitude REAL, raw_payload_id INTEGER)"""


class VehicleTests(unittest.TestCase):
    def setUp(self):
        self.f = tempfile.NamedTemporaryFile(suffix=".db", delete=False); self.f.close()
        c = sqlite3.connect(self.f.name); c.execute(DDL)
        rows = [("2026-10-30T10:00:00.000Z", "2026-10-30T09:59:00.000Z", "38", "38", "V1", "TFLO", "1", "Victoria", 90, 51.5, -0.1),
                ("2026-10-30T10:00:25.000Z", "2026-10-30T10:00:05.000Z", "38", "38", "V1", "TFLO", "1", "Victoria", 90, 51.51, -0.11),
                ("2026-10-30T10:00:25.000Z", "2026-10-30T10:00:20.000Z", "73", "73", "V2", "TFLO", "2", "Oxford Circus", 10, 51.55, -0.09)]
        c.executemany("INSERT INTO vehicle_observations (fetched_at,recorded_at,line_ref,published_line_name,vehicle_ref,operator_ref,direction_ref,destination_name,bearing,latitude,longitude) VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
        c.commit(); c.close()

    def tearDown(self):
        os.unlink(self.f.name)

    def test_so_ultimo_ciclo(self):
        out = vehicles.latest_vehicles(self.f.name)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["latitude"], 51.51)

    def test_filtro_e_staleness(self):
        out = vehicles.latest_vehicles(self.f.name, line="73")
        self.assertEqual([v["vehicle_ref"] for v in out], ["V2"])
        self.assertEqual(out[0]["staleness_s"], 5.0)

    def test_esconde_sinal_antigo(self):
        out = vehicles.latest_vehicles(self.f.name, max_staleness_s=3)
        self.assertEqual(len(out), 0)
        out = vehicles.latest_vehicles(self.f.name, max_staleness_s=10)
        self.assertEqual([v["vehicle_ref"] for v in out], ["V2"])

    def test_ordem_numerica_das_linhas(self):
        c = sqlite3.connect(self.f.name)
        c.execute("INSERT INTO vehicle_observations (fetched_at,recorded_at,line_ref,vehicle_ref,latitude,longitude) VALUES ('2026-10-30T10:00:25.000Z','2026-10-30T10:00:20.000Z','158','V3',51.6,-0.02)")
        c.commit(); c.close()
        self.assertEqual([v["line"] for v in vehicles.latest_vehicles(self.f.name)], ["38", "73", "158"])

    def test_bd_inexistente(self):
        self.assertEqual(vehicles.latest_vehicles("/nao/existe.db"), [])

    def test_bd_sem_tabela(self):
        e = tempfile.NamedTemporaryFile(suffix=".db", delete=False); e.close()
        try:
            self.assertEqual(vehicles.latest_vehicles(e.name), [])
        finally:
            os.unlink(e.name)


if __name__ == "__main__":
    unittest.main()
