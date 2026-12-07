"""Contrato da API (T03/T08/T14). FR-07: cada previsão é rastreável.

Instantes em UTC com fuso (docs/data_contract.md §4 e §9)."""
from datetime import datetime
from typing import Optional
from pydantic import AwareDatetime, BaseModel, Field


class Features(BaseModel):
    """Subconjunto de features usado para explicar alertas (FR-06)."""
    avg_speed_kmh: Optional[float] = None
    segment_delay_s: Optional[float] = None
    headway_ratio: Optional[float] = None  # headway atual / headway histórico


class PredictionIn(BaseModel):
    observation_id: str
    vehicle_id: str
    line: str
    direction: Optional[str] = None
    stop_id: str
    # Instante do reporte GPS usado na previsão; eta_seconds conta a partir daqui.
    recorded_at: AwareDatetime
    # Quando o coletor obteve esse reporte (opcional): latência recolha → previsão (T20).
    fetched_at: Optional[AwareDatetime] = None
    eta_seconds: float = Field(ge=0)
    delay_risk: float = Field(ge=0, le=1)
    horizon_min: int = 15
    model_version: str
    features: Features = Features()
    is_mock: bool = False


class PredictionBatch(BaseModel):
    """Várias previsões num só pedido (o worker da T17 envia um ciclo inteiro)."""
    predictions: list[PredictionIn] = Field(min_length=1, max_length=5000)


class Prediction(PredictionIn):
    recorded_at: Optional[datetime] = None   # nulo em linhas gravadas antes da T14
    predicted_at: datetime                   # quando a API recebeu a previsão
    expected_arrival: Optional[datetime] = None  # recorded_at + eta_seconds
    freshness_s: float                       # agora − predicted_at


class Alert(BaseModel):
    """Um alerta por autocarro enquanto o risco se mantém (T16): abre, é atualizado a cada
    previsão nova do mesmo autocarro, e fecha (closed) ou expira (expired)."""
    id: int
    created_at: datetime
    line: str
    stop_id: str                             # paragem mais próxima na última atualização
    level: str  # medium | high
    risk: float
    reasons: list[str]
    observation_id: str                      # último reporte que o manteve aberto
    model_version: str
    status: str = "open"                     # open | closed | expired
    is_mock: bool = False
    vehicle_id: Optional[str] = None         # nulo em alertas gravados antes da T16
    updated_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None


class Weather(BaseModel):
    status: str  # ok | stale | unavailable | disabled
    precipitation_mm_h: Optional[float] = None
    visibility_m: Optional[float] = None
    fetched_at: Optional[datetime] = None
    age_s: Optional[float] = None


class Vehicle(BaseModel):
    """Posição real vinda do collector.py (tabela vehicle_observations)."""
    vehicle_ref: str
    line: str
    direction_ref: Optional[str] = None  # '1'|'2' (vocabulário BODS, ver README Pitfall 6)
    destination: Optional[str] = None
    latitude: float
    longitude: float
    bearing: Optional[float] = None
    recorded_at: Optional[str] = None
    fetched_at: str
    staleness_s: Optional[float] = None  # fetched_at - recorded_at


class PredictionStats(BaseModel):
    count: int
    avg_risk: Optional[float] = None
    max_risk: Optional[float] = None
    last_predicted_at: Optional[datetime] = None
    freshness_s: Optional[float] = None


class AlertStats(BaseModel):
    open: int
    high: int
    medium: int


class LineStatus(BaseModel):
    line: str
    vehicles_active: int
    predictions: PredictionStats
    alerts: AlertStats
    uses_mock_data: bool
