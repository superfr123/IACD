"""API de consulta (T08) — FR-08 / R-08. Arranque: uvicorn app.main:app"""
import hmac
import logging
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse

from . import alerts as alert_engine
from . import seed, status, vehicles as veh
from .config import load_settings
from .repository import Repository
from .schemas import (Alert, LineStatus, Prediction, PredictionBatch, PredictionIn, Vehicle,
                      Weather)
from .weather import WeatherService

settings = load_settings()
repo = Repository(settings.database_path)
weather = WeatherService(settings.openweather_api_key, settings.weather_lat,
                         settings.weather_lon, settings.weather_cache_ttl_s,
                         settings.weather_max_calls_per_hour)
STATIC = Path(__file__).parent / "static"
log = logging.getLogger("uvicorn.error")
try:  # erros de BD dos dois motores (T05); o psycopg só existe na imagem com PostgreSQL
    import psycopg
    DB_ERRORS: tuple = (sqlite3.Error, psycopg.Error)
except ImportError:
    DB_ERRORS = (sqlite3.Error,)
PRUNE_EVERY_S = 600          # a retenção das previsões corre no máximo a cada 10 min
_last_prune = [-float("inf")]


def _evaluate_alert(p: dict) -> Optional[tuple]:
    """Ciclo de vida do alerta do autocarro (FR-06, T16), a partir de uma previsão.

    O risco é do autocarro: há no máximo um alerta aberto por vehicle_id.
    - risco acima do limiar: abre o alerta, ou atualiza o que já está aberto;
    - risco abaixo de ALERT_RISK_MEDIUM − ALERT_CLEAR_MARGIN: fecha o que está aberto;
    - entre os dois: fica como está (histerese), mas o updated_at avança: o autocarro
      continua a ser previsto, por isso o alerta não expira.
    Devolve (ação, nível): ("opened" | "updated" | "kept", nível), ("closed", None) ou None.
    """
    res = alert_engine.evaluate(settings, p["delay_risk"], p.get("features") or {},
                                weather.current())
    current = repo.open_alert(p["vehicle_id"])
    if res:
        level, reasons = res
        alert = {"line": p["line"], "stop_id": p["stop_id"], "level": level,
                 "risk": p["delay_risk"], "reasons": reasons,
                 "observation_id": p["observation_id"], "model_version": p["model_version"],
                 "vehicle_id": p["vehicle_id"], "is_mock": p.get("is_mock", False)}
        if current:
            repo.update_alert(current["id"], alert)
            return "updated", level
        repo.add_alert(alert)
        return "opened", level
    if current and alert_engine.should_close(settings, p["delay_risk"]):
        repo.close_alert(current["id"])
        return "closed", None
    if current:
        repo.touch_alert(current["id"])
        return "kept", current["level"]
    return None


def _housekeeping() -> None:
    """Expira alertas de autocarros que deixaram de ser previstos; apaga previsões antigas."""
    repo.expire_alerts(settings.alert_expire_s)
    if time.monotonic() - _last_prune[0] >= PRUNE_EVERY_S:
        _last_prune[0] = time.monotonic()
        repo.prune_predictions(settings.predictions_retention_h)


def ingest(p: dict) -> Optional[tuple]:
    """Grava a previsão (FR-07) e avalia o alerta (FR-06)."""
    repo.add_prediction(p)
    return _evaluate_alert(p)


def ingest_batch(ps: list[dict]) -> dict:
    """Grava as previsões numa transação e avalia o alerta uma vez por reporte.

    As previsões do mesmo reporte (observation_id) para várias paragens têm o mesmo
    delay_risk; avalia-se a da paragem mais próxima (menor eta_seconds), que fica como
    stop_id do alerta. Devolve as contagens: alertas ativos depois do lote (abertos,
    atualizados ou mantidos na histerese), por nível, novos e fechados.
    """
    repo.add_predictions(ps)
    nearest: dict[str, dict] = {}
    for p in ps:
        best = nearest.get(p["observation_id"])
        if best is None or p["eta_seconds"] < best["eta_seconds"]:
            nearest[p["observation_id"]] = p
    actions = [r for r in map(_evaluate_alert, nearest.values()) if r]
    _housekeeping()
    levels = [lvl for a, lvl in actions if a in ("opened", "updated", "kept")]
    return {"alerts": len(levels), "high": levels.count("high"),
            "medium": levels.count("medium"),
            "opened": sum(a == "opened" for a, _ in actions),
            "closed": sum(a == "closed" for a, _ in actions)}


def _check_key(x_api_key: str) -> None:
    if settings.internal_api_key and not hmac.compare_digest(
            x_api_key, settings.internal_api_key):
        raise HTTPException(401, "API key inválida")


@asynccontextmanager
async def lifespan(app):
    if settings.use_mock_data and repo.count_predictions() == 0:
        for p in seed.generate():
            ingest(p)
    yield


app = FastAPI(title="London Bus Delay API", version="0.2.0", lifespan=lifespan)


def _db_unavailable(request, exc):
    """BD em baixo ou a reiniciar (T05): 503 sem traceback; o repositório volta a ligar
    no pedido seguinte."""
    log.warning("BD indisponível em %s %s: %s: %s", request.method, request.url.path,
                type(exc).__name__, str(exc).splitlines()[0] if str(exc) else "")
    return JSONResponse(status_code=503, content={"detail": "base de dados indisponível"})


for _err in DB_ERRORS:
    app.add_exception_handler(_err, _db_unavailable)


@app.get("/health")
def health():
    body = {"status": "ok", "predictions": None,
            "mock_mode": settings.use_mock_data,
            "collector_db_found": veh.available(settings.bus_data_db),
            "alert_thresholds": {"medium": settings.alert_risk_medium,
                                 "high": settings.alert_risk_high}}
    try:
        body["predictions"] = repo.count_predictions()
    except DB_ERRORS as e:
        log.warning("/health: BD indisponível: %s", type(e).__name__)
        body["status"] = "db_unavailable"
        return JSONResponse(status_code=503, content=body)
    return body


@app.get("/predictions", response_model=list[Prediction])
def predictions(line: Optional[str] = None, limit: int = Query(50, ge=1, le=500)):
    """As previsões recebidas mais recentemente (todas as paragens, por ordem de chegada)."""
    return repo.list_predictions(line, limit)


@app.get("/predictions/latest", response_model=list[Prediction])
def predictions_latest(line: Optional[str] = None):
    """A previsão mais recente de cada autocarro para cada paragem à frente (o último
    reporte que o worker enviou), até PREDICTION_MAX_AGE_S: o estado atual da rede."""
    return repo.latest_predictions(line, settings.prediction_max_age_s)


@app.post("/predictions", status_code=201)
def post_prediction(p: PredictionIn, x_api_key: str = Header(default="")):
    """Publica uma previsão (testes e clientes simples; o worker usa /predictions/batch)."""
    _check_key(x_api_key)
    res = ingest(p.model_dump())
    return {"stored": True, "alert": res[1] if res else None}


@app.post("/predictions/batch", status_code=201)
def post_predictions_batch(batch: PredictionBatch, x_api_key: str = Header(default="")):
    """Usado pelo worker de inferência (T17): todas as previsões de um ciclo num pedido."""
    _check_key(x_api_key)
    counts = ingest_batch([p.model_dump() for p in batch.predictions])
    return {"stored": len(batch.predictions), **counts}


@app.get("/alerts", response_model=list[Alert])
def alerts(line: Optional[str] = None, limit: int = Query(50, ge=1, le=500),
           status_: str = Query("open", alias="status",
                                pattern="^(open|closed|expired|all)$")):
    """Alertas (por omissão os abertos, um por autocarro); status=all mostra o histórico."""
    repo.expire_alerts(settings.alert_expire_s)
    return repo.list_alerts(line, status_, limit)


@app.get("/vehicles", response_model=list[Vehicle])
def vehicles(line: Optional[str] = None, limit: int = Query(500, ge=1, le=1000),
             max_staleness_s: Optional[float] = None):
    """Última posição de cada autocarro piloto (dados reais do collector.py).

    Por defeito esconde sinais com mais de VEHICLE_MAX_STALENESS_S (300 s);
    max_staleness_s=0 mostra tudo.
    """
    limit_s = settings.vehicle_max_staleness_s if max_staleness_s is None else max_staleness_s
    return veh.latest_vehicles(settings.bus_data_db, line, limit, limit_s)


def _snapshot():
    repo.expire_alerts(settings.alert_expire_s)
    preds = repo.latest_predictions(None, settings.prediction_max_age_s)
    alerts_ = repo.list_alerts(None, "open", 500)
    vehs = veh.latest_vehicles(settings.bus_data_db, None, 1000, settings.vehicle_max_staleness_s)
    return preds, alerts_, vehs


@app.get("/lines", response_model=list[LineStatus])
def lines():
    """Estado de todas as linhas conhecidas (nos dados reais ou nas previsões)."""
    preds, alerts_, vehs = _snapshot()
    return [status.build_line_status(l, preds, alerts_, vehs)
            for l in status.known_lines(preds, alerts_, vehs)]


@app.get("/lines/{line}/status", response_model=LineStatus)
def line_status(line: str):
    preds, alerts_, vehs = _snapshot()
    if line not in status.known_lines(preds, alerts_, vehs):
        raise HTTPException(404, f"Linha {line} sem dados")
    return status.build_line_status(line, preds, alerts_, vehs)


@app.get("/weather", response_model=Weather)
def get_weather():
    return weather.current()


@app.get("/")
def dashboard():
    return FileResponse(STATIC / "dashboard.html")
