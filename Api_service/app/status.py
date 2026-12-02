"""Estado por linha (T14): junta posições reais, previsões e alertas. Lógica pura."""
from datetime import datetime
from typing import Optional


def line_sort_key(line: str):
    return (0, int(line), "") if line.isdigit() else (1, 0, line)


def _latest_per_pair(predictions: list) -> list:
    """Lista vem da mais recente para a mais antiga: fica a 1.ª por (veículo, paragem)."""
    seen, out = set(), []
    for p in predictions:
        k = (p["vehicle_id"], p["stop_id"])
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out


def build_line_status(line: str, predictions: list, alerts: list, vehicles: list) -> dict:
    preds = _latest_per_pair([p for p in predictions if p["line"] == line])
    al = [a for a in alerts if a["line"] == line]
    risks = [p["delay_risk"] for p in preds]
    last: Optional[datetime] = max((p["predicted_at"] for p in preds), default=None)
    return {
        "line": line,
        "vehicles_active": sum(1 for v in vehicles if v["line"] == line),
        "predictions": {
            "count": len(preds),
            "avg_risk": round(sum(risks) / len(risks), 3) if risks else None,
            "max_risk": max(risks) if risks else None,
            "last_predicted_at": last,
            "freshness_s": min((p["freshness_s"] for p in preds), default=None),
        },
        "alerts": {
            "open": len(al),
            "high": sum(1 for a in al if a["level"] == "high"),
            "medium": sum(1 for a in al if a["level"] == "medium"),
        },
        "uses_mock_data": any(p.get("is_mock") for p in preds) or any(a.get("is_mock") for a in al),
    }


def known_lines(predictions: list, alerts: list, vehicles: list) -> list:
    lines = {p["line"] for p in predictions} | {a["line"] for a in alerts} | {v["line"] for v in vehicles}
    return sorted(lines, key=line_sort_key)
