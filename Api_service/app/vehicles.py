"""Leitura (só leitura) da BD do collector.py do projeto — Demo/data/bus_data.db.

Dá ao dashboard autocarros REAIS enquanto o modelo (Ricardo) não produz previsões.
Abre em modo read-only para nunca interferir com o collector a escrever.
"""
import os
import sqlite3
from datetime import datetime
from typing import Optional

QUERY = """
SELECT vehicle_ref, line_ref, direction_ref, destination_name, latitude, longitude,
       bearing, recorded_at, fetched_at
FROM vehicle_observations
WHERE fetched_at = (SELECT MAX(fetched_at) FROM vehicle_observations)
  AND latitude IS NOT NULL AND longitude IS NOT NULL
  {line_filter}
ORDER BY CAST(line_ref AS INTEGER), vehicle_ref
"""


def _parse(ts: Optional[str]):
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def available(path: str) -> bool:
    if os.getenv('IACD_DB_BACKEND') == 'postgres':
        from Demo import storage
        try:
            conn = storage.connect_postgres(readonly=True)
            try:
                return bool(conn.execute("SELECT to_regclass('public.vehicle_observations') IS NOT NULL").fetchone()[0])
            finally:
                conn.close()
        except storage.db_errors():
            return False
    return os.path.exists(path)


def latest_vehicles(path: str, line: Optional[str] = None, limit: int = 500,
                    max_staleness_s: float = 0) -> list:
    """max_staleness_s > 0 esconde autocarros cujo último sinal é mais antigo (parados/depósito)."""
    if os.getenv('IACD_DB_BACKEND') == 'postgres':
        from Demo import storage
        conn = storage.connect_postgres(readonly=True)
    else:
        if not available(path):
            return []
        uri = "file:" + os.path.abspath(path).replace("\\", "/") + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2)
        conn.row_factory = sqlite3.Row
    try:
        args = [line] if line else []
        rows = conn.execute(
            QUERY.format(line_filter="AND line_ref = ?" if line else ""), args).fetchall()
    except sqlite3.OperationalError:  # tabela ainda não existe (collector nunca correu)
        return []
    finally:
        conn.close()
    out = []
    for r in rows:
        rec, fet = _parse(r["recorded_at"]), _parse(r["fetched_at"])
        stale = round((fet - rec).total_seconds(), 1) if rec and fet else None
        out.append({"vehicle_ref": r["vehicle_ref"], "line": r["line_ref"],
                    "direction_ref": r["direction_ref"], "destination": r["destination_name"],
                    "latitude": r["latitude"], "longitude": r["longitude"],
                    "bearing": r["bearing"], "recorded_at": r["recorded_at"],
                    "fetched_at": r["fetched_at"], "staleness_s": stale})
    if max_staleness_s > 0:
        out = [v for v in out if v["staleness_s"] is None or v["staleness_s"] <= max_staleness_s]
    return out[:limit]
