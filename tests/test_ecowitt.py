from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


class FakeRedis:
    def __init__(self):
        self.hashes = {}
        self.values = {}

    def hgetall(self, key):
        return self.hashes.get(key, {}).copy()

    def hset(self, key, *, mapping):
        self.hashes.setdefault(key, {}).update(mapping)

    def get(self, key):
        return self.values.get(key)


class EcowittTests(unittest.TestCase):
    def setUp(self):
        self.store = FakeRedis()
        path = Path(__file__).resolve().parents[1] / "integrations" / "ecowitt.py"
        spec = importlib.util.spec_from_file_location("ecowitt_test", path)
        self.ecowitt = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"helpers": SimpleNamespace(redis_client=self.store)}):
            spec.loader.exec_module(self.ecowitt)

    def test_upload_preserves_station_id_reading_keys_and_area_labels(self):
        self.store.hset("environment_core_settings", mapping={
            "ECOWITT_PASSKEY": "legacy-key",
            "ENVIRONMENT_ECOWITT_OUTDOOR_AREA": "Backyard",
            "ENVIRONMENT_ECOWITT_INDOOR_AREA": "Office",
        })
        payload = {
            "PASSKEY": "legacy-key",
            "stationtype": "GW1100",
            "dateutc": "2026-12-12 12:00:00",
            "tempf": "68",
            "tempinf": "70",
            "rainratein": "0",
            "soilmoisture1": "22",
        }
        snapshot = self.ecowitt.receive_upload(payload=payload)
        self.assertEqual(snapshot["provider"], "ecowitt")
        digest = hashlib.sha256(b"legacy-key").hexdigest()[:12]
        self.assertEqual(snapshot["source_id"], f"ecowitt:{digest}")
        self.assertEqual(snapshot["sample_time"], datetime(2026, 12, 12, 12, tzinfo=timezone.utc).timestamp())
        self.assertNotIn("legacy-key", json.dumps(snapshot))
        readings = {item["key"]: item for item in snapshot["readings"]}
        self.assertEqual((readings["tempf"]["value"], readings["tempf"]["area"]), (68, "Backyard"))
        self.assertEqual(readings["tempinf"]["area"], "Office")
        self.assertEqual(readings["rainratein"]["value"], 0)
        self.assertEqual(readings["soilmoisture1"]["unit"], "%")
        self.store.values["environment:latest:ecowitt"] = json.dumps(snapshot)
        self.assertTrue(self.ecowitt.integration_status()["configured"])
        device, = self.ecowitt.integration_devices()["devices"]
        self.assertEqual(device["id"], digest)
        self.assertEqual(device["name"], "GW1100")
        self.assertNotIn("PASSKEY", repr(device))

    def test_new_settings_override_legacy_values_including_an_explicitly_cleared_key(self):
        self.store.hset("environment_core_settings", mapping={"ECOWITT_PASSKEY": "old", "ENVIRONMENT_ECOWITT_OUTDOOR_AREA": "Yard"})
        self.ecowitt.save_integration_settings({"passkey": "new"})
        with self.assertRaises(PermissionError):
            self.ecowitt.receive_upload(payload={"PASSKEY": "old", "tempf": 68})
        self.ecowitt.save_integration_settings({"passkey": ""})
        settings = self.ecowitt.read_integration_settings()
        self.assertEqual(settings["passkey"], "")
        self.assertEqual(settings["outdoor_area"], "Yard")
        snapshot = self.ecowitt.receive_upload(payload={}, body="tempf=68&model=GW1100")
        self.assertEqual(snapshot["source_id"], "ecowitt:gw1100")

    def test_accepts_query_uploads_and_rejects_uploads_with_no_readings(self):
        snapshot = self.ecowitt.receive_upload(payload={}, query={"humidity": "0"})
        self.assertEqual(snapshot["readings"][0]["value"], 0)
        with self.assertRaisesRegex(ValueError, "did not include any readings"):
            self.ecowitt.receive_upload(payload={"stationtype": "GW1100", "tempf": ""})

    def test_settings_advertise_a_path_supported_by_the_tater_build(self):
        with patch.object(self.ecowitt, "find_spec", return_value=None):
            self.assertEqual(self.ecowitt.read_integration_settings()["upload_path"], self.ecowitt.LEGACY_UPLOAD_PATH)
        with patch.object(self.ecowitt, "find_spec", return_value=object()):
            self.assertEqual(self.ecowitt.read_integration_settings()["upload_path"], self.ecowitt.UPLOAD_PATH)
