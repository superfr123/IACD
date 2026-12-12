"""Intervalo entre atualizações GPS de cada autocarro (valida o ASM-01).
Uso (a partir de IACD/):  python Api_service/scripts/gps_interval_report.py [bd] [fetched_at_minimo]
Exemplo: python Api_service/scripts/gps_interval_report.py Demo/data/bus_data.db 2026-12-03T05:30:00
Só leitura. Mede a diferença entre recorded_at consecutivos DISTINTOS do mesmo veículo."""
import sqlite3
import statistics
import sys
from datetime import datetime

path = sys.argv[1] if len(sys.argv) > 1 else "Demo/data/bus_data.db"
since = sys.argv[2] if len(sys.argv) > 2 else ""
db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


rows = db.execute(
    "SELECT DISTINCT vehicle_ref, recorded_at FROM vehicle_observations "
    "WHERE recorded_at IS NOT NULL AND fetched_at >= ? ORDER BY vehicle_ref, recorded_at", (since,))
gaps, last_v, last_t = [], None, None
for v, r in rows:
    t = ts(r)
    if v == last_v:
        gaps.append((t - last_t).total_seconds())
    last_v, last_t = v, t

if not gaps:
    sys.exit("Sem dados suficientes.")
gaps.sort()
q = lambda p: gaps[min(len(gaps) - 1, int(p * len(gaps)))]
print(f"Intervalos medidos: {len(gaps)}")
print(f"Mediana: {statistics.median(gaps):.0f} s   p90: {q(0.90):.0f} s   p95: {q(0.95):.0f} s   máx: {gaps[-1]:.0f} s")
