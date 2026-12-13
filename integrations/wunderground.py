from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from collections.abc import Callable
from typing import Any

import requests

from helpers import redis_client

__version__ = "1.1.0"

SETTINGS_KEY = "wunderground_settings"
OBSERVATIONS_URL = "https://api.weather.com/v2/pws/observations/current"
FORECAST_URL = "https://api.weather.com/v3/wx/forecast/daily/5day"
ATTRIBUTION = "Data provided by Weather Underground."
OBSERVATION_INTERVAL = 300
FORECAST_INTERVAL = 1800
MAX_OBSERVATION_AGE = 3600
MAX_FORECAST_AGE = 6 * 3600
STATION_LOCATION_TTL = 7 * 86400
MIN_RATE_LIMIT_BACKOFF = 15 * 60

INTEGRATION = {
    "id": "wunderground",
    "name": "Weather Underground",
    "description": "Read current conditions and a five-day forecast for a personal weather station.",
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

# Redis shares the cache and request budget across Tater processes and restarts.
# The lock lets concurrent callers in this process reuse the same response.
_request_lock = threading.RLock()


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


def _key_id(settings: dict[str, str]) -> str:
    return hashlib.sha256(settings["api_key"].encode()).hexdigest()


def _cached_weather(settings: dict[str, str], resource: str) -> dict[str, Any]:
    key = f"wunderground:cache:{_key_id(settings)}:{settings['station_id']}:{resource}"
    raw = redis_client.get(key)
    return json.loads(raw) if raw else {}


def _retry_seconds(header: str) -> int:
    try:
        seconds = int(header)
    except (TypeError, ValueError):
        try:
            seconds = math.ceil(parsedate_to_datetime(header).timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            seconds = 0
    return max(MIN_RATE_LIMIT_BACKOFF, seconds)


def _request_json(url: str, settings: dict[str, str], params: dict[str, Any]) -> dict[str, Any]:
    try:
        response = requests.get(
            url, params={**params, "apiKey": settings["api_key"], "format": "json"},
            timeout=10, allow_redirects=False,
        )
    except requests.RequestException:
        raise WeatherUndergroundError("Could not reach Weather Underground. Try again shortly.") from None
    if response.status_code in (401, 403):
        feature = " for the five-day forecast" if url == FORECAST_URL else ""
        raise WeatherUndergroundError(f"Weather Underground rejected the API key{feature}. Check your API access in Member Settings.")
    if response.status_code == 429:
        pause = _retry_seconds(response.headers.get("Retry-After", ""))
        redis_client.set(f"wunderground:backoff:{_key_id(settings)}", "1", ex=pause)
        raise WeatherUndergroundError("Weather Underground's request limit was reached. Tater has paused requests for this key.")
    if response.status_code in (204, 404):
        feature = "forecast" if url == FORECAST_URL else "current observation"
        raise WeatherUndergroundError(f"Weather Underground has no {feature} for the station.")
    if response.status_code != 200:
        raise WeatherUndergroundError(f"Weather Underground returned HTTP {response.status_code}.")
    try:
        payload = response.json()
    except ValueError:
        raise WeatherUndergroundError("Weather Underground returned an invalid response.") from None
    if not isinstance(payload, dict):
        raise WeatherUndergroundError("Weather Underground returned an invalid response.")
    return payload


def _weather_resource(
    settings: dict[str, str], resource: str, fetch: Callable[[dict[str, str]], dict[str, Any]],
) -> dict[str, Any]:
    interval = OBSERVATION_INTERVAL if resource == "observation" else FORECAST_INTERVAL
    max_age = MAX_OBSERVATION_AGE if resource == "observation" else MAX_FORECAST_AGE
    identity = _key_id(settings)
    with _request_lock:
        cached = _cached_weather(settings, resource)
        now = time.time()
        valid = cached and now - (cached.get("observed_at") or cached["fetched_at"]) < max_age
        if valid and now - cached["fetched_at"] < interval:
            return cached
        try:
            if redis_client.get(f"wunderground:backoff:{identity}"):
                raise WeatherUndergroundError("Weather Underground requests are paused after a rate-limit response.")
            # Set the gate before the HTTP call, including attempts which fail.
            if not redis_client.set(f"wunderground:interval:{identity}:{resource}", "1", ex=interval, nx=True):
                raise WeatherUndergroundError(f"Weather Underground {resource} is waiting for its next refresh.")
            result = fetch(settings)
        except WeatherUndergroundError:
            if valid:
                return cached
            raise
        result["fetched_at"] = time.time()
        key = f"wunderground:cache:{identity}:{settings['station_id']}:{resource}"
        redis_client.set(key, json.dumps(result), ex=max_age)
        return result


def _request_observation(settings: dict[str, str]) -> dict[str, Any]:
    station = settings["station_id"]
    payload = _request_json(OBSERVATIONS_URL, settings, {
        "stationId": station, "units": "m", "numericPrecision": "decimal",
    })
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

    measurements = observation.get("metric")
    measurements = measurements if isinstance(measurements, dict) else {}
    temperature_unit, wind_unit, pressure_unit, rain_unit = "°C", "km/h", "hPa", "mm/h"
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
    latitude, longitude = observation.get("lat"), observation.get("lon")
    geocode = (
        f"{latitude:.4f},{longitude:.4f}"
        if _number(latitude) and _number(longitude) and -90 <= latitude <= 90 and -180 <= longitude <= 180
        else ""
    )
    if geocode:
        redis_client.set(_station_location_key(settings), geocode, ex=STATION_LOCATION_TTL)
    return {"station_id": station, "observed_at": observed_at, "readings": readings, "geocode": geocode}


def _observation(settings: dict[str, str], units: str) -> dict[str, Any]:
    record = _weather_resource(settings, "observation", _request_observation)
    readings = {key: dict(value) for key, value in record["readings"].items()}
    if units == "us":
        conversion = {
            "°C": (1.8, 32, "°F"), "km/h": (1 / 1.609344, 0, "mph"),
            "hPa": (1 / 33.8638866667, 0, "inHg"), "mm/h": (1 / 25.4, 0, "in/h"),
        }
        for reading in readings.values():
            transform = conversion.get(reading["unit"])
            if transform:
                scale, offset, unit = transform
                reading.update(value=round(reading["value"] * scale + offset, 2), unit=unit)
    return {"station_id": record["station_id"], "observed_at": record["observed_at"],
            "readings": readings, "attribution": ATTRIBUTION}


def fetch_current_observation(*, units: str | None = None) -> dict[str, Any]:
    settings = read_integration_settings()
    error = _configuration_error(settings)
    if error:
        raise WeatherUndergroundError(error)
    return _observation(settings, units if units in {"metric", "us"} else settings["units"])


def _forecast_value(data: dict[str, Any], field: str, index: int) -> Any:
    series = data.get(field)
    return series[index] if isinstance(series, list) and index < len(series) else None


def _forecast_number(data: dict[str, Any], field: str, index: int) -> float | None:
    value = _forecast_value(data, field, index)
    return value if _number(value) else None


def _station_location_key(settings: dict[str, str]) -> str:
    return f"wunderground:location:{_key_id(settings)}:{settings['station_id']}"


def _daypart_max(dayparts: dict[str, Any], index: int, field: str, precipitation_type: str = "") -> float | None:
    values = [
        _forecast_number(dayparts, field, part)
        for part in (index * 2, index * 2 + 1)
        if not precipitation_type or _forecast_value(dayparts, "precipType", part) == precipitation_type
    ]
    return max((value for value in values if value is not None), default=None)


def _request_forecast(settings: dict[str, str]) -> dict[str, Any]:
    geocode = _text(redis_client.get(_station_location_key(settings)))
    if not geocode:
        station = _weather_resource(settings, "observation", _request_observation)
        geocode = station.get("geocode")
    if not geocode:
        raise WeatherUndergroundError("The station observation did not include its location for the forecast.")
    data = _request_json(FORECAST_URL, settings, {"geocode": geocode, "units": "m", "language": "en-US"})
    dates = data.get("validTimeLocal")
    parts = data.get("daypart")
    dayparts = parts[0] if isinstance(parts, list) and parts and isinstance(parts[0], dict) else {}
    days = []
    for index, stamp in enumerate(dates[:5] if isinstance(dates, list) else []):
        try:
            day = date.fromisoformat(_text(stamp)[:10]).isoformat()
        except ValueError:
            continue
        indices = (index * 2, index * 2 + 1)
        phrases = (_text(_forecast_value(dayparts, "wxPhraseLong", part)) for part in indices)
        condition = next(filter(None, phrases), "")
        days.append({
            "date": day, "condition": condition, "narrative": _text(_forecast_value(data, "narrative", index)),
            "high_c": _forecast_number(data, "temperatureMax", index),
            "low_c": _forecast_number(data, "temperatureMin", index),
            "precip_mm": _forecast_number(data, "qpf", index), "precip_chance": _daypart_max(dayparts, index, "precipChance"),
            "rain_chance": _daypart_max(dayparts, index, "precipChance", "rain"), "snow_chance": _daypart_max(dayparts, index, "precipChance", "snow"),
            "wind_kph": _daypart_max(dayparts, index, "windSpeed"), "uv": _daypart_max(dayparts, index, "uvIndex"),
            "sunrise": _text(_forecast_value(data, "sunriseTimeLocal", index))[11:16],
            "sunset": _text(_forecast_value(data, "sunsetTimeLocal", index))[11:16],
        })
    if not days:
        raise WeatherUndergroundError("Weather Underground returned no daily forecasts for the station.")
    return {"station_id": settings["station_id"], "daily": days, "attribution": ATTRIBUTION}


def fetch_daily_forecast() -> dict[str, Any]:
    settings = read_integration_settings()
    error = _configuration_error(settings)
    if error:
        raise WeatherUndergroundError(error)
    return _weather_resource(settings, "forecast", _request_forecast)


def cached_daily_forecast() -> dict[str, Any]:
    settings = read_integration_settings()
    return {} if _configuration_error(settings) else _cached_weather(settings, "forecast")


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
    observation = _observation(settings, settings["units"])
    return {"ok": True, "message": f"Weather Underground has a current observation for {observation['station_id']}. {ATTRIBUTION}"}
