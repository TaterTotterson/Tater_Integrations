from __future__ import annotations

import importlib.util
import sys
import time
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


class FakeRedis:
    def __init__(self):
        self.settings = {}
        self.values = {}
        self.now = time.time()

    def get(self, key):
        value, expires = self.values.get(key, (None, 0))
        return value if self.now < expires else None

    def set(self, key, value, *, ex, nx=False):
        if nx and self.get(key) is not None:
            return None
        self.values[key] = value, self.now + ex
        return True

    def hgetall(self, key):
        return self.settings.get(key, {}).copy()

    def hset(self, key, *, mapping):
        self.settings.setdefault(key, {}).update(mapping)


class WeatherUndergroundTests(unittest.TestCase):
    def setUp(self):
        self.redis = FakeRedis()
        helpers = types.SimpleNamespace(redis_client=self.redis)
        self.request = Mock()
        self.request_error = type("RequestException", (Exception,), {})
        requests = types.SimpleNamespace(get=self.request, RequestException=self.request_error)
        source = Path(__file__).resolve().parents[1] / "integrations" / "wunderground.py"
        spec = importlib.util.spec_from_file_location("wunderground_test", source)
        self.module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"helpers": helpers, "requests": requests}):
            spec.loader.exec_module(self.module)
        self.module.time = types.SimpleNamespace(time=lambda: self.redis.now)
        self.epoch = int(self.redis.now) - 60
        self.payload = {"observations": [{
            "stationID": "KTEST01",
            "epoch": self.epoch,
            "humidity": 52, "lat": 37.01, "lon": -95.02,
            "imperial": {"temp": 68.5, "windSpeed": 0, "windGust": 3, "pressure": 29.84, "precipRate": 0},
            "metric": {"temp": 20.3, "windSpeed": 0, "windGust": 4.8, "pressure": 1010.5, "precipRate": 0},
        }]}
        self.forecast_payload = {
            "validTimeLocal": ["2026-12-13T07:00:00-0600", "2026-12-14T07:00:00-0600"],
            "temperatureMax": [None, 21], "temperatureMin": [7, 9], "qpf": [0, 4.2],
            "daypart": [{"wxPhraseLong": [None, "Clear", "Showers", "Cloudy"],
                         "precipType": [None, "rain", "rain", "rain"], "precipChance": [None, 0, 60, 5],
                         "windSpeed": [None, 9, 12, 6], "uvIndex": [None, 0, 3, 0]}],
        }
        self.request.side_effect = lambda url, **kwargs: types.SimpleNamespace(
            status_code=200, json=lambda: self.payload if url == self.module.OBSERVATIONS_URL else self.forecast_payload,
        )

    def configure(self):
        self.module.save_integration_settings({"station_id": " ktest01 ", "api_key": "private-key"})

    def test_station_readings_share_cache_and_keep_zero_values(self):
        self.configure()
        self.assertTrue(self.module.integration_status()["configured"])
        station = self.module.integration_devices()["devices"][0]
        self.assertEqual(station["id"], "KTEST01")
        self.assertEqual(station["area"], "Outside")
        self.assertEqual(station["details"]["observed_at"], self.epoch)
        self.assertEqual(station["details"]["wind_speed"], 0)
        self.assertEqual(station["details"]["precipitation_rate_unit"], "in/h")
        self.assertIn("Weather Underground", station["details"]["attribution"])
        self.assertNotIn("private-key", repr(station))
        self.module.fetch_current_observation(units="us")
        self.request.assert_called_once()
        self.assertEqual(self.request.call_args.kwargs["params"]["units"], "m")
        self.assertFalse(self.request.call_args.kwargs["allow_redirects"])
        metric = self.module.fetch_current_observation(units="metric")
        self.assertEqual(metric["readings"]["temperature"]["unit"], "°C")
        self.assertAlmostEqual(station["details"]["temperature"], 68.54)
        self.request.assert_called_once()

    def test_connection_check_uses_unsaved_settings_without_saving_them(self):
        result = self.module.run_integration_action("test", {"station_id": "ktest01", "api_key": "private-key"})
        self.assertTrue(result["ok"])
        self.assertFalse(self.module.integration_status()["configured"])

    def test_rejects_stale_observations_and_redacts_network_errors(self):
        self.configure()
        self.payload["observations"][0]["epoch"] = self.epoch - self.module.MAX_OBSERVATION_AGE
        with self.assertRaisesRegex(self.module.WeatherUndergroundError, "expired"):
            self.module.fetch_current_observation()
        self.redis.now += self.module.OBSERVATION_INTERVAL
        self.request.side_effect = self.request_error("https://api.weather.com/?apiKey=private-key")
        result = self.module.integration_devices()
        self.assertEqual(result["devices"], [])
        self.assertNotIn("private-key", result["message"])

    def test_settings_updates_preserve_existing_fields_and_invalidate_observations(self):
        self.configure()
        self.module.fetch_current_observation()
        self.module.save_integration_settings({"api_key": "new-key"})
        self.assertEqual(self.module.read_integration_settings()["station_id"], "KTEST01")
        self.module.fetch_current_observation()
        self.assertEqual(self.request.call_count, 2)
        self.assertEqual(self.request.call_args.kwargs["params"]["apiKey"], "new-key")

    def test_forecast_reuses_station_observation_and_caches_daily_response(self):
        self.configure()
        first = self.module.fetch_daily_forecast()
        first_day, second_day = first["daily"]
        self.assertEqual(first_day["condition"], "Clear")
        self.assertIsNone(first_day["high_c"])
        self.assertEqual(first_day["precip_chance"], 0)
        self.assertEqual(second_day["precip_chance"], 60)
        self.assertEqual(second_day["wind_kph"], 12)
        self.assertEqual(self.request.call_count, 2)
        self.assertEqual(self.request.call_args.args[0], self.module.FORECAST_URL)
        self.assertEqual(self.request.call_args.kwargs["params"]["geocode"], "37.0100,-95.0200")
        self.assertEqual(self.module.cached_daily_forecast(), first)
        self.assertEqual(self.module.fetch_daily_forecast(), first)
        self.module.run_integration_action("test", {})
        self.module.fetch_current_observation(units="us")
        self.assertEqual(self.request.call_count, 2)
        self.redis.now += self.module.FORECAST_INTERVAL + 1
        self.module.fetch_daily_forecast()
        self.assertEqual(self.request.call_count, 3)
        self.assertEqual(self.request.call_args.args[0], self.module.FORECAST_URL)

    def test_request_intervals_are_shared_by_station_and_connection_checks(self):
        self.configure()
        for _ in range(10):
            self.module.run_integration_action("test", {})
        with self.assertRaisesRegex(self.module.WeatherUndergroundError, "next refresh"):
            self.module.run_integration_action("test", {"station_id": "OTHER"})
        self.request.assert_called_once()

    def test_rate_limit_cools_down_all_requests_on_the_key_and_preserves_recent_cache(self):
        self.configure()
        observation = self.module.fetch_current_observation()
        self.request.side_effect = None
        self.request.return_value = types.SimpleNamespace(status_code=429, headers={"Retry-After": "3600"})
        with self.assertRaisesRegex(self.module.WeatherUndergroundError, "request limit"):
            self.module.fetch_daily_forecast()
        self.redis.now += self.module.OBSERVATION_INTERVAL + 1
        self.assertEqual(self.module.fetch_current_observation(), observation)
        self.redis.now += self.module.FORECAST_INTERVAL
        with self.assertRaisesRegex(self.module.WeatherUndergroundError, "paused"):
            self.module.fetch_daily_forecast()
        self.assertEqual(self.request.call_count, 2)
