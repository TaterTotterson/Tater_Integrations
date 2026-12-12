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
        self.epoch = int(time.time()) - 60
        self.payload = {"observations": [{
            "stationID": "KTEST01",
            "epoch": self.epoch,
            "humidity": 52,
            "imperial": {"temp": 68.5, "windSpeed": 0, "windGust": 3, "pressure": 29.84, "precipRate": 0},
            "metric": {"temp": 20.3, "windSpeed": 0, "windGust": 4.8, "pressure": 1010.5, "precipRate": 0},
        }]}
        self.request.return_value = types.SimpleNamespace(status_code=200, json=lambda: self.payload)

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
        self.assertEqual(self.request.call_args.kwargs["params"]["units"], "e")
        self.assertFalse(self.request.call_args.kwargs["allow_redirects"])
        metric = self.module.fetch_current_observation(units="metric")
        self.assertEqual(metric["readings"]["temperature"]["unit"], "°C")
        self.assertEqual(self.request.call_args.kwargs["params"]["units"], "m")
        self.assertEqual(self.request.call_count, 2)

    def test_connection_check_uses_unsaved_settings_without_saving_them(self):
        result = self.module.run_integration_action("test", {"station_id": "ktest01", "api_key": "private-key"})
        self.assertTrue(result["ok"])
        self.assertFalse(self.module.integration_status()["configured"])

    def test_rejects_stale_observations_and_redacts_network_errors(self):
        self.configure()
        self.payload["observations"][0]["epoch"] = self.epoch - self.module.MAX_OBSERVATION_AGE
        with self.assertRaisesRegex(self.module.WeatherUndergroundError, "expired"):
            self.module.fetch_current_observation()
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
