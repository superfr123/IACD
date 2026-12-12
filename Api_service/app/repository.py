"""Persistência de previsões e alertas (T14 / T16 / FR-07 / R-08).

PostgreSQL em runtime T05; SQLite continua disponível para testes locais.
"""
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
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
  status TEXT NOT NULL DEFAULT 'open', is_mock INTEGER NOT NULL DEFAULT 0,
  vehicle_id TEXT, updated_at TEXT, closed_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_alert_status_vehicle ON alerts(status, vehicle_id);
"""


# Colunas acrescentadas depois da primeira versão: ficheiros antigos recebem-nas no arranque.
_ADDED_COLUMNS = {
    "predictions": {"recorded_at": "TEXT", "fetched_at": "TEXT"},             # T14
    "alerts": {"vehicle_id": "TEXT", "updated_at": "TEXT", "closed_at": "TEXT"},   # T16
}


def _now():
    return datetime.now(timezone.utc)


def _iso(ts):
    """datetime com fuso → texto ISO 8601 em UTC (None fica None)."""
    return None if ts is None else ts.astimezone(timezone.utc).isoformat()


def _parse(ts):
    return None if ts is None else datetime.fromisoformat(ts)


def _prediction(r, now) -> dict:
    d = dict(r)
    d["features"] = json.loads(d["features"])
    d["is_mock"] = bool(d["is_mock"])
    d["predicted_at"] = _parse(d["predicted_at"])
    d["recorded_at"] = _parse(d["recorded_at"])
    d["fetched_at"] = _parse(d["fetched_at"])
    d["expected_arrival"] = (d["recorded_at"] + timedelta(seconds=d["eta_seconds"])
                             if d["recorded_at"] else None)
    d["freshness_s"] = round((now - d["predicted_at"]).total_seconds(), 1)
    return d


def _alert(r) -> dict:
    d = dict(r)
    d["reasons"] = json.loads(d["reasons"])
    d["is_mock"] = bool(d["is_mock"])
    for k in ("created_at", "updated_at", "closed_at"):
        d[k] = _parse(d.get(k))
    return d


class Repository:
    def __init__(self, path):
        self._lock = threading.Lock()
        self._postgres = os.getenv('IACD_DB_BACKEND') == 'postgres'
        self._storage = None
        if self._postgres:
            from Demo import storage
            self._storage = storage
            # Sem POSTGRES_PASSWORD falha já (ValueError). Com a BD em baixo, a API arranca
            # na mesma: _session() volta a ligar em cada pedido e a API responde 503 até lá.
            try:
                self._db = storage.connect_postgres()
            except storage.db_errors():
                self._db = None
            return  # the PostgreSQL schema is created by the deployment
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

    @contextmanager
    def _session(self):
        with self._lock:
            if self._postgres and self._db is None:
                self._db = self._storage.connect_postgres()
            try:
                yield
                if self._postgres:
                    self._db.commit()  # finish read transactions too
            except Exception:
                if self._postgres:
                    self._db = self._storage.recover_connection(self._db)
                else:
                    self._db.rollback()
                raise

    def close(self):
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    # -- previsões ---------------------------------------------------------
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
        with self._session():
            self._db.executemany(
                "INSERT INTO predictions (observation_id, vehicle_id, line, direction,"
                " stop_id, eta_seconds, delay_risk, horizon_min, model_version,"
                " features, is_mock, predicted_at, recorded_at, fetched_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            self._db.commit()
        return [{**p, "predicted_at": ts} for p in ps]

    def list_predictions(self, line=None, limit=50):
        sql, args = "SELECT * FROM predictions", []
        if line:
            sql += " WHERE line=?"; args.append(line)
        sql += " ORDER BY predicted_at DESC, id DESC LIMIT ?"; args.append(limit)
        now = _now()
        with self._session():
            rows = self._db.execute(sql, args).fetchall()
        return [_prediction(r, now) for r in rows]

    def latest_predictions(self, line=None, max_age_s=300):
        """As previsões do pedido mais recente de cada autocarro (um reporte: todas as
        paragens à frente), recebidas há no máximo max_age_s. As fictícias (is_mock) não
        envelhecem. Ordenadas por linha, autocarro e ETA."""
        now = _now()
        cutoff = (now - timedelta(seconds=max_age_s)).isoformat()
        sql = ("SELECT p.* FROM predictions p JOIN ("
               " SELECT vehicle_id, MAX(predicted_at) AS last FROM predictions"
               " WHERE predicted_at >= ? OR is_mock = 1 GROUP BY vehicle_id) l"
               " ON p.vehicle_id = l.vehicle_id AND p.predicted_at = l.last")
        args = [cutoff]
        if line:
            sql += " WHERE p.line = ?"; args.append(line)
        sql += " ORDER BY p.line, p.vehicle_id, p.eta_seconds"
        with self._session():
            rows = self._db.execute(sql, args).fetchall()
        return [_prediction(r, now) for r in rows]

    def prune_predictions(self, older_than_h: float) -> int:
        """Apaga as previsões recebidas há mais de older_than_h horas (não as fictícias)."""
        cutoff = (_now() - timedelta(hours=older_than_h)).isoformat()
        with self._session():
            n = self._db.execute("DELETE FROM predictions WHERE predicted_at < ? AND is_mock = 0",
                                 (cutoff,)).rowcount
            self._db.commit()
        return n

    def count_predictions(self):
        with self._session():
            return self._db.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]

    # -- alertas (um aberto por autocarro) ---------------------------------
    def add_alert(self, a: dict) -> int:
        now = _now().isoformat()
        with self._session():
            cur = self._db.execute(
                "INSERT INTO alerts (created_at, updated_at, line, stop_id, level, risk, reasons,"
                " observation_id, model_version, is_mock, vehicle_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)" + (" RETURNING id" if self._postgres else ""),
                (now, now, a["line"], a["stop_id"], a["level"], a["risk"],
                 json.dumps(a["reasons"], ensure_ascii=False), a["observation_id"],
                 a["model_version"], int(a.get("is_mock", False)), a.get("vehicle_id")))
            alert_id = cur.fetchone()[0] if self._postgres else cur.lastrowid
            self._db.commit()
            return alert_id

    def open_alert(self, vehicle_id):
        """O alerta aberto deste autocarro, ou None."""
        with self._session():
            r = self._db.execute(
                "SELECT * FROM alerts WHERE status = 'open' AND vehicle_id = ?"
                " ORDER BY id DESC LIMIT 1", (vehicle_id,)).fetchone()
        return _alert(r) if r else None

    def update_alert(self, alert_id: int, a: dict) -> None:
        """Novo estado de um alerta aberto (nível, risco, motivos, paragem, reporte)."""
        with self._session():
            self._db.execute(
                "UPDATE alerts SET updated_at=?, line=?, stop_id=?, level=?, risk=?, reasons=?,"
                " observation_id=?, model_version=? WHERE id=?",
                (_now().isoformat(), a["line"], a["stop_id"], a["level"], a["risk"],
                 json.dumps(a["reasons"], ensure_ascii=False), a["observation_id"],
                 a["model_version"], alert_id))
            self._db.commit()

    def touch_alert(self, alert_id: int) -> None:
        """Só o updated_at: o autocarro continua previsto, com o risco na histerese (T18)."""
        with self._session():
            self._db.execute("UPDATE alerts SET updated_at=? WHERE id=? AND status='open'",
                             (_now().isoformat(), alert_id))
            self._db.commit()

    def close_alert(self, alert_id: int, status: str = "closed") -> None:
        with self._session():
            self._db.execute("UPDATE alerts SET status=?, closed_at=? WHERE id=? AND status='open'",
                             (status, _now().isoformat(), alert_id))
            self._db.commit()

    def expire_alerts(self, max_age_s: float) -> int:
        """Alertas abertos sem atualização há mais de max_age_s passam a 'expired'
        (o autocarro deixou de ser previsto). Os fictícios (is_mock) não expiram."""
        now = _now()
        cutoff = (now - timedelta(seconds=max_age_s)).isoformat()
        with self._session():
            n = self._db.execute(
                "UPDATE alerts SET status='expired', closed_at=? WHERE status='open' AND is_mock=0"
                " AND COALESCE(updated_at, created_at) < ?", (now.isoformat(), cutoff)).rowcount
            self._db.commit()
        return n

    def list_alerts(self, line=None, status="open", limit=50):
        """status: open | closed | expired | all. Os mais recentemente atualizados primeiro."""
        sql, where, args = "SELECT * FROM alerts", [], []
        if status != "all":
            where.append("status=?"); args.append(status)
        if line:
            where.append("line=?"); args.append(line)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY COALESCE(updated_at, created_at) DESC, id DESC LIMIT ?"; args.append(limit)
        with self._session():
            rows = self._db.execute(sql, args).fetchall()
        return [_alert(r) for r in rows]
