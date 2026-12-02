"""Meteorologia via OpenWeather (T10 / FR-03 / R-03).

Plano: cache, quotas e fallback; não bloquear o MVP.
Só usa a biblioteca standard. `fetch` e `clock` são injetáveis (testes).
"""
import json
import logging
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Callable, Optional

log = logging.getLogger("weather")
URL = "https://api.openweathermap.org/data/2.5/weather"


def _http_fetch(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.load(r)


def parse_openweather(payload: dict) -> dict:
    """Extrai precipitação (mm/h) e visibilidade (m), como pede FR-03."""
    rain = (payload.get("rain") or {}).get("1h", 0.0)
    snow = (payload.get("snow") or {}).get("1h", 0.0)
    return {
        "precipitation_mm_h": float(rain) + float(snow),
        "visibility_m": float(payload["visibility"]) if "visibility" in payload else None,
    }


class WeatherService:
    def __init__(self, api_key, lat, lon, ttl_s=600, max_calls_per_hour=60,
                 fetch: Callable[[str], dict] = _http_fetch,
                 clock: Callable[[], float] = time.time):
        self.api_key, self.lat, self.lon = api_key, lat, lon
        self.ttl_s, self.max_calls = ttl_s, max_calls_per_hour
        self._fetch, self._clock = fetch, clock
        self._cache: Optional[dict] = None
        self._cache_ts = 0.0
        self._calls: list = []

    def _quota_ok(self, now):
        self._calls = [t for t in self._calls if now - t < 3600]
        return len(self._calls) < self.max_calls

    def _result(self, status, now):
        if not self._cache:
            return {"status": status, "precipitation_mm_h": None,
                    "visibility_m": None, "fetched_at": None, "age_s": None}
        return {**self._cache, "status": status,
                "fetched_at": datetime.fromtimestamp(self._cache_ts, timezone.utc),
                "age_s": round(now - self._cache_ts, 1)}

    def current(self) -> dict:
        now = self._clock()
        if not self.api_key:
            return self._result("disabled", now)
        if self._cache and now - self._cache_ts < self.ttl_s:
            return self._result("ok", now)
        if not self._quota_ok(now):  # respeitar quotas (CON-01)
            return self._result("stale" if self._cache else "unavailable", now)
        q = urllib.parse.urlencode({"lat": self.lat, "lon": self.lon,
                                    "appid": self.api_key, "units": "metric"})
        self._calls.append(now)
        try:
            self._cache = parse_openweather(self._fetch(f"{URL}?{q}"))
            self._cache_ts = now
            return self._result("ok", now)
        except Exception as e:  # falha transitória: última leitura (NFR-03)
            log.warning("OpenWeather falhou (%s). Chave ainda inativa? Erro 401 = chave inválida/por ativar.", e)
            return self._result("stale" if self._cache else "unavailable", now)
