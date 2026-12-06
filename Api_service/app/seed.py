"""Dados FICTÍCIOS para a demo da T08. Marcados is_mock=True e mostrados como tal."""
import random
from datetime import datetime, timedelta, timezone

LINES = {"38": ["490000001", "490000002"], "73": ["490000003", "490000004"],
         "158": ["490000005", "490000006"]}


def generate(n_per_line=4, seed=42):
    rnd = random.Random(seed)
    now = datetime.now(timezone.utc)
    out = []
    for line, stops in LINES.items():
        for i in range(n_per_line):
            fetched = now - timedelta(seconds=rnd.randint(1, 25))
            recorded = fetched - timedelta(seconds=rnd.randint(10, 90))
            out.append({
                "observation_id": f"mock-{line}-{i}", "vehicle_id": f"MOCK{line}{i}",
                "line": line, "direction": rnd.choice(["inbound", "outbound"]),
                "stop_id": rnd.choice(stops), "recorded_at": recorded, "fetched_at": fetched,
                "eta_seconds": rnd.randint(60, 900),
                "delay_risk": round(rnd.random(), 2), "horizon_min": 15,
                "model_version": "mock-0.0",
                "features": {"avg_speed_kmh": round(rnd.uniform(4, 25), 1),
                             "segment_delay_s": rnd.randint(0, 240),
                             "headway_ratio": round(rnd.uniform(0.8, 2.2), 2)},
                "is_mock": True})
    return out
