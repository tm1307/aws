"""Public Open-Meteo atmospheric visibility & temperature adapter with 5-min cache and offline fallback."""

from __future__ import annotations

import json
import time
import urllib.request
from typing import Any, Dict

from backend.core.network_graph import STATIONS


_WEATHER_CACHE: Dict[str, Dict[str, Any]] = {}
CACHE_TTL_SEC = 300.0


def fetch_station_weather(station_code: str, fallback_visibility_m: float = 180.0, force_offline: bool = False) -> Dict[str, Any]:
    """Fetch live visibility & temperature from Open-Meteo, falling back deterministically if offline."""
    station = STATIONS.get(station_code)
    if not station:
        return {
            "station": station_code,
            "visibility_m": float(fallback_visibility_m),
            "temperature_c": 9.5,
            "humidity_pct": 88,
            "source": "FALLBACK_UNKNOWN_STATION",
        }

    now = time.time()
    cached = _WEATHER_CACHE.get(station_code)
    if cached and (now - cached["_fetched_at"]) < CACHE_TTL_SEC:
        return {k: v for k, v in cached.items() if k != "_fetched_at"}

    if not force_offline:
        url = (
            "https://api.open-meteo.com/v1/forecast"
            f"?latitude={station['lat']}&longitude={station['lon']}"
            "&current=visibility,temperature_2m,relative_humidity_2m"
        )
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "FogLine-AWS-Hackathon/1.0"})
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            cur = data.get("current", {})
            vis = float(cur.get("visibility", fallback_visibility_m))
            vis = max(20.0, min(5000.0, vis))
            result = {
                "station": station_code,
                "station_name": station["name"],
                "visibility_m": round(vis, 0),
                "temperature_c": round(float(cur.get("temperature_2m", 9.5)), 1),
                "humidity_pct": int(round(float(cur.get("relative_humidity_2m", 88)))),
                "source": "OPEN_METEO_LIVE",
            }
            _WEATHER_CACHE[station_code] = {**result, "_fetched_at": now}
            return result
        except Exception:
            pass

    return {
        "station": station_code,
        "station_name": station["name"],
        "visibility_m": float(fallback_visibility_m),
        "temperature_c": 8.2,
        "humidity_pct": 92,
        "source": "DETERMINISTIC_OFFLINE_FALLBACK",
    }
