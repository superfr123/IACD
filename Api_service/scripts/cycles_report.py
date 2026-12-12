"""Relatório sobre ciclos do collector e entrada/saída de autocarros.
Uso (a partir de IACD/):  python Api_service/scripts/cycles_report.py [caminho_da_bd]
Só leitura: não altera a base de dados."""
import sqlite3
import sys
from datetime import datetime

path = sys.argv[1] if len(sys.argv) > 1 else "Demo/data/bus_data.db"
db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


cycles = [r[0] for r in db.execute(
    "SELECT DISTINCT fetched_at FROM vehicle_observations ORDER BY fetched_at")]
print(f"Ciclos: {len(cycles)}   de {cycles[0]}   até {cycles[-1]}")

# 1) Corridas contínuas: um intervalo > 90 s entre ciclos conta como pausa do collector
runs, start = [], 0
for i in range(1, len(cycles)):
    if (ts(cycles[i]) - ts(cycles[i - 1])).total_seconds() > 90:
        runs.append((start, i - 1)); start = i
runs.append((start, len(cycles) - 1))
print(f"\nCorridas contínuas do collector: {len(runs)}")
for a, b in runs:
    print(f"  {cycles[a]} -> {cycles[b]}  ({b - a + 1} ciclos)")

# 2) Dentro de cada corrida: quantos entram e saem entre ciclos consecutivos
members = {}
for fetched, veh in db.execute(
        "SELECT fetched_at, vehicle_ref FROM vehicle_observations"):
    members.setdefault(fetched, set()).add(veh)

print("\nDentro das corridas (ciclo anterior -> seguinte):")
tot_in = tot_out = pairs = 0
for a, b in runs:
    for i in range(a + 1, b + 1):
        prev, cur = members[cycles[i - 1]], members[cycles[i]]
        tot_in += len(cur - prev); tot_out += len(prev - cur); pairs += 1
print(f"  transições analisadas: {pairs}")
print(f"  autocarros que entraram (total): {tot_in}")
print(f"  autocarros que saíram   (total): {tot_out}")
if pairs:
    print(f"  média por transição: +{tot_in / pairs:.2f} / -{tot_out / pairs:.2f}")

# 3) Tamanho da frota visível ao longo do tempo
sizes = [len(members[c]) for c in cycles]
print(f"\nAutocarros por ciclo: mín {min(sizes)}, máx {max(sizes)}, "
      f"último {sizes[-1]}")
