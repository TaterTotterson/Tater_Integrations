from __future__ import annotations

import math
import re
import threading
import time
from datetime import datetime
from typing import Any

import requests

from helpers import redis_client

__version__ = "1.0.0"

SETTINGS_KEY = "wunderground_settings"
OBSERVATIONS_URL = "https://api.weather.com/v2/pws/observations/current"
ATTRIBUTION = "Data provided by Weather Underground."
CACHE_SECONDS = 300
MAX_OBSERVATION_AGE = 3600

INTEGRATION = {
    "id": "wunderground",
    "name": "Weather Underground",
    "description": "Read current conditions from a personal weather station using your own Weather Underground API key.",
    "badge": "WU",
    "order": 71,
    "capabilities": ["sensor", "temperature", "humidity", "pressure", "wind_speed", "precipitation_rate"],
    "fields": [
        {"key": "api_key", "label": "Weather Underground API Key", "type": "password", "default": ""},
        {"key": "station_id", "label": "Station ID", "type": "text", "default": "", "placeholder": "KMAHANOV10"},
        {"key": "units", "label": "Station Units", "type": "select", "options": ["us", "metric"], "default": "us"},
    ],
    "actions": [
        {"id": "test", "label": "Test Connection", "status": "Checks for a current reading from the station."},
    ],
}

# The device catalog and Weather Forecast share observations. Keep at most one per unit system.
_observation_lock = threading.Lock()
_observation_cache: dict[str, tuple[tuple[str, str], float, dict[str, Any]]] = {}


class WeatherUndergroundError(RuntimeError):
    pass


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").strip()
    return str(value or "").strip()


def _settings(values: dict[str, Any]) -> dict[str, str]:
    return {
        "api_key": _text(values.get("api_key")),
        "station_id": _text(values.get("station_id")).upper(),
        "units": "metric" if _text(values.get("units")).lower() == "metric" else "us",
    }


def read_integration_settings() -> dict[str, str]:
    raw = redis_client.hgetall(SETTINGS_KEY) or {}
    return _settings({_text(key): value for key, value in raw.items()})


def _configuration_error(settings: dict[str, str]) -> str:
    if not settings["api_key"]:
        return "A Weather Underground API key is required."
    if not re.fullmatch(r"[A-Z0-9_-]+", settings["station_id"]):
        return "Enter a valid Weather Underground station ID."
    return ""


def save_integration_settings(payload: dict[str, Any]) -> dict[str, str]:
    # Write only submitted fields so independent edits cannot overwrite each other.
    current = read_integration_settings()
    submitted = {key: payload[key] for key in current if key in payload and payload[key] is not None}
    settings = _settings({**current, **submitted})
    if "station_id" in submitted and settings["station_id"] and not re.fullmatch(r"[A-Z0-9_-]+", settings["station_id"]):
        raise ValueError("Enter a valid Weather Underground station ID.")
    if submitted:
        redis_client.hset(SETTINGS_KEY, mapping={key: settings[key] for key in submitted})
    return read_integration_settings()


def integration_status() -> dict[str, Any]:
    error = _configuration_error(read_integration_settings())
    return {"configured": not error, "message": error or "Weather Underground is configured."}


def _number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _observed_at(observation: dict[str, Any]) -> float | None:
    epoch = observation.get("epoch")
    if _number(epoch) and epoch > 0:
        return epoch
    utc = _text(observation.get("obsTimeUtc"))
    if utc:
        try:
            parsed = datetime.fromisoformat(utc.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed.timestamp()
        except ValueError:
            pass
    return None


def _request_observation(settings: dict[str, str]) -> dict[str, Any]:
    station = settings["station_id"]
    metric = settings["units"] == "metric"
    try:
        response = requests.get(
            OBSERVATIONS_URL,
            params={
                "stationId": station,
                "apiKey": settings["api_key"],
                "format": "json",
                "units": "m" if metric else "e",
                "numericPrecision": "decimal",
            },
            timeout=10,
            allow_redirects=False,
        )
    except requests.RequestException:
        raise WeatherUndergroundError("Could not reach Weather Underground. Try again shortly.") from None

    if response.status_code in (401, 403):
        raise WeatherUndergroundError("Weather Underground rejected the API key. Check your API access in Member Settings.")
    if response.status_code in (204, 404):
        raise WeatherUndergroundError(f"Weather Underground has no current observation for {station}.")
    if response.status_code == 429:
        raise WeatherUndergroundError("Weather Underground's request limit was reached. Try again later.")
    if response.status_code != 200:
        raise WeatherUndergroundError(f"Weather Underground returned HTTP {response.status_code}.")

    try:
        payload = response.json()
    except ValueError:
        raise WeatherUndergroundError("Weather Underground returned an invalid response.") from None
    observations = payload.get("observations") if isinstance(payload, dict) else None
    observation = next(
        (
            row for row in observations
            if isinstance(row, dict) and _text(row.get("stationID")).upper() == station
        ),
        None,
    ) if isinstance(observations, list) else None
    if observation is None:
        raise WeatherUndergroundError(f"Weather Underground has no current observation for {station}.")
    observed_at = _observed_at(observation)
    if observed_at is not None and time.time() - observed_at >= MAX_OBSERVATION_AGE:
        raise WeatherUndergroundError(f"Weather Underground's latest observation for {station} has expired.")

    measurements = observation.get("metric" if metric else "imperial")
    measurements = measurements if isinstance(measurements, dict) else {}
    temperature_unit, wind_unit, pressure_unit, rain_unit = (
        ("°C", "km/h", "hPa", "mm/h") if metric else ("°F", "mph", "inHg", "in/h")
    )
    fields = (
        ("temperature", "Temperature", measurements.get("temp"), temperature_unit),
        ("humidity", "Humidity", observation.get("humidity"), "%"),
        ("pressure", "Pressure", measurements.get("pressure"), pressure_unit),
        ("wind_speed", "Wind speed", measurements.get("windSpeed"), wind_unit),
        ("wind_gust", "Wind gust", measurements.get("windGust"), wind_unit),
        ("precipitation_rate", "Precipitation rate", measurements.get("precipRate"), rain_unit),
    )
    readings = {
        key: {"label": label, "value": value, "unit": unit}
        for key, label, value, unit in fields
        if _number(value)
    }
    if not readings:
        raise WeatherUndergroundError(f"Weather Underground returned no current measurements for {station}.")
    return {"station_id": station, "observed_at": observed_at, "readings": readings, "attribution": ATTRIBUTION}


def fetch_current_observation(*, units: str | None = None) -> dict[str, Any]:
    settings = read_integration_settings()
    if units in ("us", "metric"):
        settings["units"] = units
    error = _configuration_error(settings)
    if error:
        raise WeatherUndergroundError(error)
    unit_system = settings["units"]
    identity = (settings["station_id"], settings["api_key"])
    with _observation_lock:
        cached = _observation_cache.get(unit_system)
        if cached and cached[0] == identity and time.monotonic() < cached[1]:
            return cached[2]
        observation = _request_observation(settings)
        age = time.time() - observation["observed_at"] if observation["observed_at"] is not None else 0
        lifetime = min(CACHE_SECONDS, max(0, MAX_OBSERVATION_AGE - age))
        _observation_cache[unit_system] = (identity, time.monotonic() + lifetime, observation)
        return observation


def integration_devices() -> dict[str, Any]:
    try:
        observation = fetch_current_observation()
    except WeatherUndergroundError as exc:
        return {"devices": [], "message": str(exc)}
    station = observation["station_id"]
    readings = observation["readings"]
    details = {"observed_at": observation["observed_at"], "attribution": observation["attribution"]}
    for key, reading in readings.items():
        details[key] = reading["value"]
        details[f"{key}_unit"] = reading["unit"]
    return {
        "devices": [{
            "id": station,
            "name": f"Weather Underground {station}",
            "type": "sensor",
            "area": "Outside",
            "capabilities": ["sensor", *readings],
            "status": "online",
            "details": details,
        }],
        "message": ATTRIBUTION,
    }


def run_integration_action(action_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    if action_id != "test":
        raise KeyError("Unsupported Weather Underground action.")
    current = read_integration_settings()
    settings = _settings({**current, **{key: payload[key] for key in current if key in payload}})
    error = _configuration_error(settings)
    if error:
        raise ValueError(error)
    observation = _request_observation(settings)
    return {"ok": True, "message": f"Received a current observation for {observation['station_id']}. {ATTRIBUTION}"}
