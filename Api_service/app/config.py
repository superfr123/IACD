"""Configuração externa (NFR-02 / R-09): nada de parâmetros no código."""
import os
from dataclasses import dataclass


def _f(name, default):
    return float(os.getenv(name, default))


@dataclass(frozen=True)
class Settings:
    database_path: str
    openweather_api_key: str
    weather_lat: float
    weather_lon: float
    weather_cache_ttl_s: int
    weather_max_calls_per_hour: int
    alert_risk_medium: float
    alert_risk_high: float
    alert_rain_mm_h: float
    alert_visibility_m: float
    alert_low_speed_kmh: float
    alert_headway_ratio: float
    use_mock_data: bool
    internal_api_key: str
    bus_data_db: str
    alert_min_segment_delay_s: float
    vehicle_max_staleness_s: float
    alert_clear_margin: float
    alert_expire_s: float
    prediction_max_age_s: float
    predictions_retention_h: float


def load_settings() -> Settings:
    return Settings(
        database_path=os.getenv("DATABASE_PATH", "./predictions.db"),
        openweather_api_key=os.getenv("OPENWEATHER_API_KEY", ""),
        weather_lat=_f("WEATHER_LAT", 51.5074),
        weather_lon=_f("WEATHER_LON", -0.1278),
        weather_cache_ttl_s=int(_f("WEATHER_CACHE_TTL_S", 600)),
        weather_max_calls_per_hour=int(_f("WEATHER_MAX_CALLS_PER_HOUR", 60)),
        alert_risk_medium=_f("ALERT_RISK_MEDIUM", 0.50),
        alert_risk_high=_f("ALERT_RISK_HIGH", 0.75),
        alert_rain_mm_h=_f("ALERT_RAIN_MM_H", 2.5),
        alert_visibility_m=_f("ALERT_VISIBILITY_M", 1000),
        alert_low_speed_kmh=_f("ALERT_LOW_SPEED_KMH", 8),
        alert_headway_ratio=_f("ALERT_HEADWAY_RATIO", 1.5),
        use_mock_data=os.getenv("USE_MOCK_DATA", "true").lower() == "true",
        internal_api_key=os.getenv("INTERNAL_API_KEY", ""),
        bus_data_db=os.getenv("BUS_DATA_DB", "../Demo/data/bus_data.db"),
        alert_min_segment_delay_s=_f("ALERT_MIN_SEGMENT_DELAY_S", 60),
        # 300 s = LIVE_MAX_STALENESS_S do contrato (docs/data_contract.md §4)
        vehicle_max_staleness_s=_f("VEHICLE_MAX_STALENESS_S", 300),
        # Ciclo de vida dos alertas (T16): um alerta aberto por autocarro; fecha quando o
        # risco desce abaixo de ALERT_RISK_MEDIUM − ALERT_CLEAR_MARGIN; expira sem
        # atualização durante ALERT_EXPIRE_S (o autocarro deixou de ser previsto).
        alert_clear_margin=_f("ALERT_CLEAR_MARGIN", 0.05),
        alert_expire_s=_f("ALERT_EXPIRE_S", 300),
        # /predictions/latest e /lines: a última previsão de cada autocarro, até esta idade.
        prediction_max_age_s=_f("PREDICTION_MAX_AGE_S", 300),
        # Previsões mais antigas são apagadas (o worker grava ~1 milhão por dia).
        predictions_retention_h=_f("PREDICTIONS_RETENTION_H", 24),
    )
