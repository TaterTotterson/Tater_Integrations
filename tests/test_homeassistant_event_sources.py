from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

if "requests" not in sys.modules:
    requests = types.ModuleType("requests")
    packages = types.ModuleType("requests.packages")
    urllib3 = types.ModuleType("requests.packages.urllib3")
    exceptions = types.ModuleType("requests.packages.urllib3.exceptions")

    class InsecureRequestWarning(Warning):
        pass

    exceptions.InsecureRequestWarning = InsecureRequestWarning
    urllib3.exceptions = exceptions
    packages.urllib3 = urllib3
    requests.packages = packages
    sys.modules["requests"] = requests
    sys.modules["requests.packages"] = packages
    sys.modules["requests.packages.urllib3"] = urllib3
    sys.modules["requests.packages.urllib3.exceptions"] = exceptions

helpers = types.ModuleType("helpers")
helpers.redis_client = None
sys.modules.setdefault("helpers", helpers)

from integrations import homeassistant


class HomeAssistantEventSourceTests(unittest.TestCase):
    def test_tunable_white_light_advertises_white_tone_not_rgb(self) -> None:
        entity_id = "light.sconce"
        attrs = {
            "supported_color_modes": ["color_temp"],
            "color_mode": "color_temp",
            "color_temp_kelvin": 3500,
            "min_color_temp_kelvin": 2700,
            "max_color_temp_kelvin": 6000,
            "rgb_color": [255, 215, 200],
        }
        capabilities = homeassistant._homeassistant_entity_capabilities(entity_id, attrs)
        actions = homeassistant._homeassistant_entity_actions(entity_id, capabilities)
        self.assertIn("set_color_temperature", actions)
        self.assertNotIn("set_color", actions)
        details = homeassistant._homeassistant_entity_details({"attributes": attrs}, entity_id=entity_id)
        self.assertEqual(details["color_temp_kelvin"], 3500)
        self.assertEqual(details["min_color_temp_kelvin"], 2700)
        self.assertNotIn("rgb_color", details)

    def test_white_tone_calls_light_turn_on_with_kelvin(self) -> None:
        with (
            patch.object(homeassistant, "load_homeassistant_config", return_value={"base": "http://ha.test", "token": "test"}),
            patch.object(homeassistant, "call_service_sync", return_value=[]) as service,
        ):
            homeassistant.run_integration_device_action("set_color_temperature", "light.sconce", {"color_temp_kelvin": 3500})
        self.assertEqual(service.call_args.kwargs["domain"], "light")
        self.assertEqual(service.call_args.kwargs["service"], "turn_on")
        self.assertEqual(service.call_args.kwargs["service_data"], {"color_temp_kelvin": 3500})

    def test_door_binary_sensor_declares_open_and_close(self) -> None:
        sources = homeassistant._homeassistant_entity_event_sources(
            "binary_sensor.front_door",
            "off",
            {"device_class": "door"},
        )

        self.assertEqual(
            sources,
            [
                {
                    "type": "door",
                    "ref": "binary_sensor.front_door",
                    "trigger_events": ["opens", "closes"],
                    "state_on": "on",
                    "state_off": "off",
                }
            ],
        )

    def test_motion_binary_sensor_declares_only_motion(self) -> None:
        sources = homeassistant._homeassistant_entity_event_sources(
            "binary_sensor.laundry_motion",
            "off",
            {"device_class": "motion"},
        )

        self.assertEqual(sources[0]["trigger_events"], ["motion"])

    def test_washer_enum_uses_reported_states(self) -> None:
        sources = homeassistant._homeassistant_entity_event_sources(
            "sensor.washer_state",
            "washing",
            {
                "device_class": "enum",
                "options": ["inactive", "washing", "rinsing", "wash_done"],
            },
        )

        self.assertEqual(sources[0]["trigger_events"], ["changed", "equals"])
        self.assertEqual(
            sources[0]["state_options"],
            ["inactive", "washing", "rinsing", "wash_done"],
        )

    def test_text_sensor_without_options_allows_exact_state_match(self) -> None:
        sources = homeassistant._homeassistant_entity_event_sources(
            "sensor.washer_state",
            "wash_done",
            {},
        )

        self.assertEqual(sources[0]["trigger_events"], ["changed", "equals"])
        self.assertNotIn("state_options", sources[0])

    def test_numeric_sensor_declares_threshold_events(self) -> None:
        sources = homeassistant._homeassistant_entity_event_sources(
            "sensor.washer_power",
            "412.5",
            {"device_class": "power", "unit_of_measurement": "W"},
        )

        self.assertEqual(sources[0]["trigger_events"], ["changed", "above", "below"])
        self.assertEqual(sources[0]["unit"], "W")

    def test_stream_camera_advertises_real_clip_capability_and_action(self) -> None:
        attrs = {"supported_features": homeassistant.HOMEASSISTANT_CAMERA_STREAM_FEATURE}
        with patch.object(homeassistant.shutil, "which", return_value="/usr/bin/ffmpeg"):
            capabilities = homeassistant._homeassistant_entity_capabilities("camera.front", attrs)

        self.assertIn("video_clip", capabilities)
        self.assertIn("stream", capabilities)
        self.assertEqual(
            homeassistant._homeassistant_entity_actions("camera.front", capabilities),
            ["camera_snapshot", "camera_stream", "camera_clip"],
        )

    def test_camera_without_stream_does_not_advertise_clip(self) -> None:
        with patch.object(homeassistant.shutil, "which", return_value="/usr/bin/ffmpeg"):
            capabilities = homeassistant._homeassistant_entity_capabilities(
                "camera.front",
                {"supported_features": 0},
            )

        self.assertNotIn("video_clip", capabilities)
        self.assertEqual(
            homeassistant._homeassistant_entity_actions("camera.front", capabilities),
            ["camera_snapshot"],
        )

    def test_camera_stream_action_returns_hls_url_without_downloading_video(self) -> None:
        with patch.object(
            homeassistant,
            "_homeassistant_camera_stream_url",
            return_value="https://ha.invalid/api/hls/token/playlist.m3u8",
        ) as stream:
            result = homeassistant.run_integration_device_action("camera_stream", "camera.front", {})

        self.assertEqual(result["format"], "hls")
        self.assertEqual(result["url"], "https://ha.invalid/api/hls/token/playlist.m3u8")
        stream.assert_called_once_with("camera.front")


if __name__ == "__main__":
    unittest.main()
