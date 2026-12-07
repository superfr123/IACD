"""Motor de alertas (R-07 / FR-06). Lógica pura, sem I/O -> fácil de testar."""
from typing import Optional
from .config import Settings


def evaluate(settings: Settings, risk: float, features: dict,
             weather: Optional[dict] = None):
    """Devolve (level, reasons) ou None se não houver alerta.

    O nível vem do risco do modelo; os motivos explicam o alerta (FR-06).
    A meteorologia só contextualiza, nunca cria alertas sozinha.
    """
    if risk >= settings.alert_risk_high:
        level = "high"
    elif risk >= settings.alert_risk_medium:
        level = "medium"
    else:
        return None

    reasons = [f"Risco de atraso estimado {risk:.0%}"]

    speed = features.get("avg_speed_kmh")
    if speed is not None and speed <= settings.alert_low_speed_kmh:
        reasons.append(f"Velocidade média baixa ({speed:.1f} km/h)")

    delay = features.get("segment_delay_s")
    if delay is not None and delay >= settings.alert_min_segment_delay_s:
        reasons.append(f"Atraso no segmento de {delay:.0f} s")

    ratio = features.get("headway_ratio")
    if ratio is not None and ratio >= settings.alert_headway_ratio:
        reasons.append(f"Intervalo entre autocarros {ratio:.1f}x o habitual")

    if weather and weather.get("status") in ("ok", "stale"):
        rain = weather.get("precipitation_mm_h")
        if rain is not None and rain >= settings.alert_rain_mm_h:
            reasons.append(f"Chuva forte ({rain:.1f} mm/h)")
        vis = weather.get("visibility_m")
        if vis is not None and vis <= settings.alert_visibility_m:
            reasons.append(f"Visibilidade reduzida ({vis:.0f} m)")

    return level, reasons


def should_close(settings: Settings, risk: float) -> bool:
    """Um alerta aberto fecha quando o risco desce abaixo do limiar médio menos a margem.

    Histerese (T16): um risco a oscilar à volta do limiar não abre e fecha alertas a
    cada ciclo do worker; entre o limiar e o limiar − margem o alerta fica como está.
    """
    return risk < settings.alert_risk_medium - settings.alert_clear_margin
