from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

helpers = types.ModuleType("helpers")
helpers.redis_client = None
sys.modules.setdefault("helpers", helpers)

from integrations import hue


class HueBrightnessActionTests(unittest.TestCase):
    def _run(self, action: str, payload: dict):
        with (
            patch.object(
                hue,
                "read_hue_settings",
                return_value={
                    "HUE_BRIDGE_HOST": "http://hue.test",
                    "HUE_APP_KEY": "test-key",
                    "HUE_TIMEOUT_SECONDS": 10,
                },
            ),
            patch.object(hue, "_hue_v2_put", return_value={"data": []}) as put,
        ):
            result = hue.run_integration_device_action(action, "light:test-light", payload)
        return result, put.call_args

    def test_turn_on_honors_explicit_brightness(self) -> None:
        result, call = self._run("turn_on", {"brightness_pct": 20})

        self.assertTrue(result["ok"])
        self.assertEqual(result["action"], "turn_on")
        self.assertEqual(
            call.args[3],
            {
                "on": {"on": True},
                "dimming": {"brightness": 20.0},
            },
        )

    def test_turn_on_without_brightness_keeps_plain_power_action(self) -> None:
        _result, call = self._run("turn_on", {})

        self.assertEqual(call.args[3], {"on": {"on": True}})

    def test_zero_brightness_turns_light_off(self) -> None:
        _result, call = self._run("turn_on", {"brightness": 0})

        self.assertEqual(call.args[3], {"on": {"on": False}})

    def test_white_tone_uses_mirek_without_changing_brightness(self) -> None:
        result, call = self._run("set_color_temperature", {"color_temp_kelvin": 4000})
        self.assertTrue(result["ok"])
        self.assertEqual(call.args[3], {"on": {"on": True}, "color_temperature": {"mirek": 250}})

    def test_tunable_white_is_independent_of_rgb(self) -> None:
        row = {
            "color_temperature": {
                "mirek": 250, "mirek_valid": True,
                "mirek_schema": {"mirek_minimum": 200, "mirek_maximum": 500},
            },
        }
        actions = hue._hue_resource_actions(row, "light")
        self.assertIn("set_color_temperature", actions)
        self.assertNotIn("set_color", actions)
        details = hue._hue_resource_details(row, "light")
        self.assertEqual(details["min_color_temp_kelvin"], 2000)
        self.assertEqual(details["max_color_temp_kelvin"], 5000)
        self.assertEqual(details["color_temp_kelvin"], 4000)


if __name__ == "__main__":
    unittest.main()
