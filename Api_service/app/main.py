"""API de consulta (T08) — FR-08 / R-08. Arranque: uvicorn app.main:app"""
import hmac
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse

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


def _evaluate_alert(p: dict) -> Optional[tuple]:
    """Avalia o alerta (FR-06) de uma previsão e grava-o se houver."""
    res = alert_engine.evaluate(settings, p["delay_risk"], p.get("features") or {},
                                weather.current())
    if res:
        level, reasons = res
        repo.add_alert({"line": p["line"], "stop_id": p["stop_id"], "level": level,
                        "risk": p["delay_risk"], "reasons": reasons,
                        "observation_id": p["observation_id"],
                        "model_version": p["model_version"],
                        "is_mock": p.get("is_mock", False)})
    return res


def ingest(p: dict) -> Optional[tuple]:
    """Grava a previsão (FR-07) e avalia o alerta (FR-06)."""
    repo.add_prediction(p)
    return _evaluate_alert(p)


def ingest_batch(ps: list[dict]) -> list[str]:
    """Grava as previsões numa transação e avalia um alerta por reporte (observation_id).

    O risco é do autocarro, não da paragem: as previsões do mesmo reporte para várias
    paragens têm o mesmo delay_risk, e avaliá-las todas repetiria o alerta. Avalia-se
    a da paragem mais próxima (menor eta_seconds). Devolve os níveis dos alertas criados.
    """
    repo.add_predictions(ps)
    nearest: dict[str, dict] = {}
    for p in ps:
        best = nearest.get(p["observation_id"])
        if best is None or p["eta_seconds"] < best["eta_seconds"]:
            nearest[p["observation_id"]] = p
    levels = []
    for p in nearest.values():
        res = _evaluate_alert(p)
        if res:
            levels.append(res[0])
    return levels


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


app = FastAPI(title="London Bus Delay API", version="0.1.0", lifespan=lifespan)


@app.get("/health")
def health():
    return {"status": "ok", "predictions": repo.count_predictions(),
            "mock_mode": settings.use_mock_data,
            "collector_db_found": veh.available(settings.bus_data_db)}


@app.get("/predictions", response_model=list[Prediction])
def predictions(line: Optional[str] = None, limit: int = Query(50, ge=1, le=500)):
    return repo.list_predictions(line, limit)


@app.post("/predictions", status_code=201)
def post_prediction(p: PredictionIn, x_api_key: str = Header(default="")):
    """Publica uma previsão (testes e clientes simples; o worker usa /predictions/batch)."""
    _check_key(x_api_key)
    res = ingest(p.model_dump())
    return {"stored": True, "alert": res[0] if res else None}


@app.post("/predictions/batch", status_code=201)
def post_predictions_batch(batch: PredictionBatch, x_api_key: str = Header(default="")):
    """Usado pelo worker de inferência (T17): todas as previsões de um ciclo num pedido."""
    _check_key(x_api_key)
    levels = ingest_batch([p.model_dump() for p in batch.predictions])
    return {"stored": len(batch.predictions), "alerts": len(levels),
            "high": levels.count("high"), "medium": levels.count("medium")}


@app.get("/alerts", response_model=list[Alert])
def alerts(line: Optional[str] = None, limit: int = Query(50, ge=1, le=500)):
    return repo.list_alerts(line, "open", limit)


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
    preds = repo.list_predictions(None, 500)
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
