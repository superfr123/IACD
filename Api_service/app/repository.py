"""Persistência de previsões e alertas (T14 / FR-07 / R-08).

SQLite agora; quando o Francisco migrar para PostgreSQL (T05) só esta
camada muda (a API não conhece o motor de BD).
"""
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS predictions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  observation_id TEXT NOT NULL, vehicle_id TEXT NOT NULL,
  line TEXT NOT NULL, direction TEXT, stop_id TEXT NOT NULL,
  eta_seconds REAL NOT NULL, delay_risk REAL NOT NULL,
  horizon_min INTEGER NOT NULL, model_version TEXT NOT NULL,
  features TEXT NOT NULL, is_mock INTEGER NOT NULL DEFAULT 0,
  predicted_at TEXT NOT NULL,
  recorded_at TEXT, fetched_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_pred_line_time ON predictions(line, predicted_at DESC);
CREATE INDEX IF NOT EXISTS ix_pred_time ON predictions(predicted_at DESC);
CREATE TABLE IF NOT EXISTS alerts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT NOT NULL, line TEXT NOT NULL, stop_id TEXT NOT NULL,
  level TEXT NOT NULL, risk REAL NOT NULL, reasons TEXT NOT NULL,
  observation_id TEXT NOT NULL, model_version TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open', is_mock INTEGER NOT NULL DEFAULT 0
);
"""


# Colunas acrescentadas depois da primeira versão: ficheiros antigos recebem-nas no arranque.
_ADDED_COLUMNS = {"predictions": {"recorded_at": "TEXT", "fetched_at": "TEXT"}}


def _now():
    return datetime.now(timezone.utc)


def _iso(ts):
    """datetime com fuso → texto ISO 8601 em UTC (None fica None)."""
    return None if ts is None else ts.astimezone(timezone.utc).isoformat()


def _parse(ts):
    return None if ts is None else datetime.fromisoformat(ts)


class Repository:
    def __init__(self, path):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._migrate()
        self._db.executescript(SCHEMA)

    def _migrate(self):
        for table, cols in _ADDED_COLUMNS.items():
            have = {r[1] for r in self._db.execute(f"PRAGMA table_info({table})")}
            if not have:
                continue  # tabela nova: criada já completa pelo SCHEMA
            for name, sql_type in cols.items():
                if name not in have:
                    self._db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}")
        self._db.commit()

    def close(self):
        with self._lock:
            self._db.close()

    def add_prediction(self, p: dict) -> dict:
        return self.add_predictions([p])[0]

    def add_predictions(self, ps: list) -> list:
        """Grava várias previsões numa só transação (todas com o mesmo predicted_at)."""
        ts = _now()
        rows = [(p["observation_id"], p["vehicle_id"], p["line"], p.get("direction"),
                 p["stop_id"], p["eta_seconds"], p["delay_risk"], p["horizon_min"],
                 p["model_version"], json.dumps(p.get("features") or {}),
                 int(p.get("is_mock", False)), ts.isoformat(),
                 _iso(p.get("recorded_at")), _iso(p.get("fetched_at")))
                for p in ps]
        with self._lock:
            self._db.executemany(
                "INSERT INTO predictions (observation_id, vehicle_id, line, direction,"
                " stop_id, eta_seconds, delay_risk, horizon_min, model_version,"
                " features, is_mock, predicted_at, recorded_at, fetched_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            self._db.commit()
        return [{**p, "predicted_at": ts} for p in ps]

    def add_alert(self, a: dict) -> int:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO alerts (created_at, line, stop_id, level, risk, reasons,"
                " observation_id, model_version, is_mock) VALUES (?,?,?,?,?,?,?,?,?)",
                (_now().isoformat(), a["line"], a["stop_id"], a["level"], a["risk"],
                 json.dumps(a["reasons"], ensure_ascii=False), a["observation_id"],
                 a["model_version"], int(a.get("is_mock", False))))
            self._db.commit()
            return cur.lastrowid

    def list_predictions(self, line=None, limit=50):
        sql, args = "SELECT * FROM predictions", []
        if line:
            sql += " WHERE line=?"; args.append(line)
        sql += " ORDER BY predicted_at DESC, id DESC LIMIT ?"; args.append(limit)
        now = _now()
        out = []
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        for r in rows:
            d = dict(r)
            d["features"] = json.loads(d["features"])
            d["is_mock"] = bool(d["is_mock"])
            d["predicted_at"] = _parse(d["predicted_at"])
            d["recorded_at"] = _parse(d["recorded_at"])
            d["fetched_at"] = _parse(d["fetched_at"])
            d["expected_arrival"] = (d["recorded_at"] + timedelta(seconds=d["eta_seconds"])
                                     if d["recorded_at"] else None)
            d["freshness_s"] = round((now - d["predicted_at"]).total_seconds(), 1)
            out.append(d)
        return out

    def list_alerts(self, line=None, status="open", limit=50):
        sql, args = "SELECT * FROM alerts WHERE status=?", [status]
        if line:
            sql += " AND line=?"; args.append(line)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"; args.append(limit)
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["reasons"] = json.loads(d["reasons"])
            d["is_mock"] = bool(d["is_mock"])
            d["created_at"] = datetime.fromisoformat(d["created_at"])
            out.append(d)
        return out

    def count_predictions(self):
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]
