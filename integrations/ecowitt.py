from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import time
from datetime import datetime, timezone
from importlib.util import find_spec
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qsl

from helpers import redis_client

__version__ = "1.0.1"

SETTINGS_KEY = "ecowitt_settings"
UPLOAD_PATH = "/api/integrations/ecowitt/webhook"
LEGACY_UPLOAD_PATH = "/api/cores/environment_core/webhook/ecowitt"
LATEST_KEY = "environment:latest:ecowitt"
LEGACY_SETTINGS_KEY = "environment_core_settings"
LEGACY_FIELDS = {
    "passkey": "ECOWITT_PASSKEY",
    "outdoor_area": "ENVIRONMENT_ECOWITT_OUTDOOR_AREA",
    "indoor_area": "ENVIRONMENT_ECOWITT_INDOOR_AREA",
}

INTEGRATION = {
    "id": "ecowitt",
    "name": "Ecowitt",
    "description": "Receive local weather station uploads using Ecowitt Custom Server.",
    "badge": "EW",
    "order": 72,
    "capabilities": ["sensor", "temperature", "humidity"],
    "webhook": {"auth": "integration", "methods": ["GET", "POST"]},
    "fields": [
        {"key": "upload_path", "label": "Custom Server Path", "type": "text", "default": "", "read_only": True,
         "description": "Select the Ecowitt protocol and enter your Tater host, port, and this path in the station's Custom Server settings."},
        {"key": "passkey", "label": "Station PASSKEY", "type": "password", "default": "",
         "description": "Optional. Set this to your station's PASSKEY to verify uploads."},
        {"key": "outdoor_area", "label": "Outdoor Area", "type": "text", "default": "Outside"},
        {"key": "indoor_area", "label": "Indoor Area", "type": "text", "default": "Inside"},
    ],
}


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").strip()
    return str(value).strip() if value is not None else ""


def _as_float(value: Any) -> float | None:
    try:
        number = float(_text(value))
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _stored_settings(client: Any, key: str) -> dict[str, str]:
    return {_text(field): _text(value) for field, value in (client.hgetall(key) or {}).items()}


def read_integration_settings(client: Any = None) -> dict[str, str]:
    store = redis_client if client is None else client
    current = _stored_settings(store, SETTINGS_KEY)
    if any(field not in current for field in LEGACY_FIELDS):
        legacy = _stored_settings(store, LEGACY_SETTINGS_KEY)
        for field, old_field in LEGACY_FIELDS.items():
            current.setdefault(field, legacy.get(old_field, ""))
    # Older Tater builds receive the same uploads through Environment Core's forwarding handler.
    try:
        supports_integration_uploads = find_spec("tater.extensions.environment") is not None
    except ModuleNotFoundError:
        supports_integration_uploads = False
    return {
        "upload_path": UPLOAD_PATH if supports_integration_uploads else LEGACY_UPLOAD_PATH,
        "passkey": current["passkey"],
        "outdoor_area": current["outdoor_area"] or "Outside",
        "indoor_area": current["indoor_area"] or "Inside",
    }


def save_integration_settings(payload: dict[str, Any]) -> dict[str, str]:
    mapping = {field: _text(payload[field]) for field in LEGACY_FIELDS if field in payload}
    if mapping:
        redis_client.hset(SETTINGS_KEY, mapping=mapping)
    return read_integration_settings()


def _latest_station() -> dict[str, Any]:
    raw = redis_client.get(LATEST_KEY)
    if not raw:
        return {}
    try:
        snapshot = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return snapshot if isinstance(snapshot, dict) else {}


def integration_status() -> dict[str, Any]:
    latest = _latest_station()
    return {
        "configured": bool(latest),
        "last_upload": latest.get("received_at"),
        "message": "Ecowitt station has reported readings." if latest else "Waiting for an Ecowitt Custom Server upload.",
    }


def integration_devices() -> dict[str, Any]:
    latest = _latest_station()
    if not latest.get("source_id"):
        return {"devices": [], "message": "Waiting for an Ecowitt Custom Server upload."}
    readings = [
        {"key": row["key"], "label": row["label"], "display": row["display"], "area": row.get("area", "")}
        for row in latest.get("readings", [])
        if row.get("category") != "system"
    ]
    return {"devices": [{
        "id": latest["source_id"].removeprefix("ecowitt:"),
        "name": latest.get("model") or latest.get("stationtype") or "Ecowitt Station",
        "type": "sensor",
        "details": {"last_upload": latest.get("received_at"), "readings": readings},
    }]}

ECOWITT_FIELD_META: Dict[str, Tuple[str, str, str]] = {
    "tempf": ("Outdoor Temperature", "temperature", "F"),
    "tempinf": ("Indoor Temperature", "temperature", "F"),
    "dewptf": ("Dew Point", "temperature", "F"),
    "feelslikef": ("Feels Like", "temperature", "F"),
    "windchillf": ("Wind Chill", "temperature", "F"),
    "heatindexf": ("Heat Index", "temperature", "F"),
    "humidity": ("Outdoor Humidity", "humidity", "%"),
    "humidityin": ("Indoor Humidity", "humidity", "%"),
    "baromrelin": ("Relative Pressure", "pressure", "inHg"),
    "baromabsin": ("Absolute Pressure", "pressure", "inHg"),
    "winddir": ("Wind Direction", "wind", "deg"),
    "windspeedmph": ("Wind Speed", "wind", "mph"),
    "windgustmph": ("Wind Gust", "wind", "mph"),
    "maxdailygust": ("Max Daily Gust", "wind", "mph"),
    "rainratein": ("Rain Rate", "rain", "in/hr"),
    "eventrainin": ("Event Rain", "rain", "in"),
    "hourlyrainin": ("Hourly Rain", "rain", "in"),
    "dailyrainin": ("Daily Rain", "rain", "in"),
    "weeklyrainin": ("Weekly Rain", "rain", "in"),
    "monthlyrainin": ("Monthly Rain", "rain", "in"),
    "yearlyrainin": ("Yearly Rain", "rain", "in"),
    "totalrainin": ("Total Rain", "rain", "in"),
    "rrain_piezo": ("Piezo Rain Rate", "rain", "mm/hr"),
    "erain_piezo": ("Piezo Event Rain", "rain", "mm"),
    "hrain_piezo": ("Piezo Hourly Rain", "rain", "mm"),
    "drain_piezo": ("Piezo Daily Rain", "rain", "mm"),
    "wrain_piezo": ("Piezo Weekly Rain", "rain", "mm"),
    "mrain_piezo": ("Piezo Monthly Rain", "rain", "mm"),
    "yrain_piezo": ("Piezo Yearly Rain", "rain", "mm"),
    "last24hrain_piezo": ("Piezo Last 24h Rain", "rain", "mm"),
    "srain_piezo": ("Rain State", "rain", ""),
    "solarradiation": ("Solar Radiation", "solar", "W/m2"),
    "uv": ("UV Index", "solar", ""),
    "lightning": ("Lightning Distance", "lightning", "mi"),
    "lightning_num": ("Lightning Strikes", "lightning", ""),
    "lightning_time": ("Last Lightning", "lightning", ""),
    "co2": ("CO2", "air", "ppm"),
    "pm25_ch1": ("PM2.5 Channel 1", "air", "ug/m3"),
    "pm25_avg_24h_ch1": ("PM2.5 24h Channel 1", "air", "ug/m3"),
}


def _clean_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", _text(value).lower()).strip("_")


def _parse_dateutc(value: Any) -> Optional[float]:
    text = _text(value).replace("+", " ")
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            continue
    return None


def _format_ts(ts: Any) -> str:
    value = _as_float(ts)
    if not value:
        return "n/a"
    return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")


def _passkey_hash(value: Any) -> str:
    text = _text(value)
    if not text:
        return ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _source_id_from_payload(payload: Dict[str, Any]) -> str:
    pass_hash = _passkey_hash(_incoming_passkey(payload))
    if pass_hash:
        return f"ecowitt:{pass_hash[:12]}"
    model = _clean_key(payload.get("model") or payload.get("stationtype"))
    return f"ecowitt:{model or 'unknown'}"


def _value_label(value: Any, unit: str = "") -> str:
    number = _as_float(value)
    if number is not None:
        rounded = round(number, 2)
        if float(rounded).is_integer():
            text = str(int(rounded))
        else:
            text = str(rounded).rstrip("0").rstrip(".")
    else:
        text = _text(value)
    return f"{text} {unit}".strip()


def _humanize_key(key: str) -> str:
    text = key.replace("_", " ")
    text = re.sub(r"([a-z]+)(\d+)$", r"\1 \2", text)
    return " ".join(part.upper() if part in {"uv", "pm25", "co2"} else part.capitalize() for part in text.split())


def _ecowitt_dynamic_meta(key: str) -> Tuple[str, str, str]:
    token = _clean_key(key)
    if token in ECOWITT_FIELD_META:
        return ECOWITT_FIELD_META[token]
    if re.fullmatch(r"temp\d+f", token):
        return (f"Temperature {token[4:-1]}", "temperature", "F")
    if re.fullmatch(r"humidity\d+", token):
        return (f"Humidity {token[8:]}", "humidity", "%")
    if re.fullmatch(r"soiltemp\d+f", token):
        return (f"Soil Temperature {token[8:-1]}", "soil", "F")
    if re.fullmatch(r"soilmoisture\d+", token):
        return (f"Soil Moisture {token[12:]}", "soil", "%")
    if token.startswith("pm25_"):
        return (_humanize_key(token), "air", "ug/m3")
    if token.startswith("leak"):
        return (_humanize_key(token), "leak", "")
    if token.endswith("batt") or token.endswith("battery") or "batt" in token:
        return (_humanize_key(token), "battery", "")
    if token in {"stationtype", "model", "freq", "dateutc"}:
        return (_humanize_key(token), "system", "")
    return (_humanize_key(token), "other", "")


def _is_low_battery(key: str, value: Any) -> bool:
    number = _as_float(value)
    if number is None:
        return _text(value).lower() in {"low", "1", "true", "bad"}
    token = _clean_key(key)
    if token.endswith("batt") and number in {0.0, 1.0}:
        return number == 1.0
    return number <= 1.2 if number > 0 else False


def _battery_status_label(key: str, value: Any) -> str:
    token = _clean_key(key)
    number = _as_float(value)
    if token.endswith("batt") and number in {0.0, 1.0}:
        return "Low" if number == 1.0 else "OK"
    return _value_label(value)


def _normalize_ecowitt_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    clean: Dict[str, Any] = {}
    for key, value in (payload or {}).items():
        raw_key = _text(key)
        if not raw_key:
            continue
        clean[raw_key] = _text(value)

    now_ts = time.time()
    sample_ts = _parse_dateutc(clean.get("dateutc")) or now_ts
    passkey = _incoming_passkey(clean)
    pass_hash = _passkey_hash(passkey)
    source_id = _source_id_from_payload(clean)

    readings: List[Dict[str, Any]] = []
    raw_safe: Dict[str, Any] = {}
    for key, value in clean.items():
        key_l = _clean_key(key)
        if key_l == "passkey":
            raw_safe["PASSKEY"] = f"sha256:{pass_hash[:12]}" if pass_hash else ""
            continue
        label, category, unit = _ecowitt_dynamic_meta(key_l)
        numeric = _as_float(value)
        display_value = _battery_status_label(key_l, value) if category == "battery" else _value_label(value, unit)
        row = {
            "key": key_l,
            "label": label,
            "category": category,
            "unit": unit,
            "value": numeric if numeric is not None else value,
            "display": display_value,
        }
        if category == "battery":
            row["tone"] = "danger" if _is_low_battery(key_l, value) else "good"
        readings.append(row)
        raw_safe[key] = value

    readings.sort(key=lambda row: (str(row.get("category") or ""), str(row.get("label") or "")))
    return {
        "provider": "ecowitt",
        "source_id": source_id,
        "stationtype": _text(clean.get("stationtype")),
        "model": _text(clean.get("model")),
        "frequency": _text(clean.get("freq")),
        "received_at": now_ts,
        "sample_time": sample_ts,
        "sample_time_text": _format_ts(sample_ts),
        "passkey_hash": pass_hash,
        "readings": readings,
        "raw": raw_safe,
    }


def _ecowitt_area_for_key(key: Any, settings: Dict[str, Any]) -> str:
    token = _clean_key(key)
    indoor_area = _text(settings.get("indoor_area")) or "Inside"
    outdoor_area = _text(settings.get("outdoor_area")) or "Outside"
    if token in {"tempinf", "humidityin", "baromabsin"} or token.endswith("in"):
        return indoor_area
    if token in {"stationtype", "model", "freq", "dateutc"} or "batt" in token:
        return ""
    return outdoor_area


def _apply_ecowitt_areas(snapshot: Dict[str, Any], settings: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(snapshot, dict):
        return {}
    for row in snapshot.get("readings") or []:
        if not isinstance(row, dict):
            continue
        area = _ecowitt_area_for_key(row.get("key"), settings)
        if area:
            row["area"] = area
    return snapshot


def _payload_from_webhook(payload: Dict[str, Any], body: str = "") -> Dict[str, Any]:
    values: Dict[str, Any] = {}
    if isinstance(payload, dict):
        for key, value in payload.items():
            if isinstance(value, list):
                values[key] = value[-1] if value else ""
            else:
                values[key] = value
    if not values and body:
        values.update({key: value for key, value in parse_qsl(body, keep_blank_values=True)})
    return values


def _incoming_passkey(values: dict[str, Any]) -> str:
    return next((_text(value) for key, value in values.items() if _clean_key(key) == "passkey"), "")


def receive_upload(
    *,
    payload: dict[str, Any],
    query: dict[str, Any] | None = None,
    body: str = "",
    client: Any = None,
) -> dict[str, Any]:
    settings = read_integration_settings(client)
    incoming = _payload_from_webhook(payload, body)
    for key, value in (query or {}).items():
        incoming.setdefault(key, value)
    expected = settings["passkey"].encode("utf-8")
    if expected and not hmac.compare_digest(_incoming_passkey(incoming).encode("utf-8"), expected):
        raise PermissionError("Ecowitt PASSKEY did not match the integration settings.")
    snapshot = _apply_ecowitt_areas(_normalize_ecowitt_payload(incoming), settings)
    if not any(row["category"] != "system" and row["value"] != "" for row in snapshot["readings"]):
        raise ValueError("Ecowitt upload did not include any readings.")
    return snapshot



def handle_integration_webhook(
    *,
    payload: dict[str, Any],
    query: dict[str, Any],
    body: str,
    method: str,
    headers: dict[str, str],
    client: Any,
) -> dict[str, Any]:
    from tater.extensions.environment import store_environment_snapshot

    snapshot = receive_upload(payload=payload, query=query, body=body, client=client)
    store_environment_snapshot(client, snapshot)
    return {
        "ok": True,
        "message": "OK",
        "provider": snapshot["provider"],
        "reading_count": len(snapshot["readings"]),
        "source_id": snapshot["source_id"],
    }
