from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from adam import runtime_config
from adam.xbee.config import get_effective_xbee_config


def _reset_runtime_cache() -> None:
    runtime_config._CACHE_MTIME = None
    runtime_config._CACHE_DATA = None


class XBeeRuntimeConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.runtime_path = Path(self.tmp_dir.name) / "runtime.json"
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "ADAM_RUNTIME_CONFIG_PATH": str(self.runtime_path),
            },
            clear=False,
        )
        self.env_patch.start()
        for name in (
            "ARU_XBEE_ENABLED",
            "ARU_XBEE_SEND_CAPTURES",
            "ARU_XBEE_SEND_ALARMS",
            "ARU_XBEE_IMAGE_MODE",
            "ARU_XBEE_IMAGE_MAX_ATTEMPTS",
        ):
            os.environ.pop(name, None)
        _reset_runtime_cache()

    def tearDown(self) -> None:
        self.env_patch.stop()
        _reset_runtime_cache()
        self.tmp_dir.cleanup()

    def test_runtime_xbee_flags_override_environment(self) -> None:
        applied, errors = runtime_config.apply_runtime_updates(
            {
                "ARU_XBEE_ENABLED": True,
                "ARU_XBEE_SEND_CAPTURES": False,
                "ARU_XBEE_SEND_ALARMS": True,
                "ARU_XBEE_IMAGE_MODE": "none",
                "ARU_XBEE_IMAGE_MAX_ATTEMPTS": 1,
            }
        )

        self.assertEqual(errors, [])
        self.assertIs(applied["ARU_XBEE_ENABLED"], True)
        self.assertIs(applied["ARU_XBEE_SEND_CAPTURES"], False)
        self.assertIs(applied["ARU_XBEE_SEND_ALARMS"], True)
        self.assertEqual(applied["ARU_XBEE_IMAGE_MODE"], "none")
        self.assertEqual(applied["ARU_XBEE_IMAGE_MAX_ATTEMPTS"], 1)

        config = get_effective_xbee_config()
        self.assertIs(config["xbee_enabled"], True)
        self.assertIs(config["send_captures"], False)
        self.assertIs(config["send_alarms"], True)
        self.assertEqual(config["image_mode"], "none")
        self.assertEqual(config["image_max_attempts"], 1)
        self.assertEqual(config["sources"]["xbee_enabled"], "runtime")
        self.assertEqual(config["sources"]["send_captures"], "runtime")
        self.assertEqual(config["sources"]["send_alarms"], "runtime")
        self.assertEqual(config["sources"]["image_mode"], "runtime")
        self.assertEqual(config["sources"]["image_max_attempts"], "runtime")

    def test_capture_toggle_cannot_bypass_master_disable(self) -> None:
        applied, errors = runtime_config.apply_runtime_updates(
            {
                "ARU_XBEE_ENABLED": False,
                "ARU_XBEE_SEND_CAPTURES": True,
                "ARU_XBEE_SEND_ALARMS": True,
            }
        )

        self.assertEqual(errors, [])
        self.assertIs(applied["ARU_XBEE_ENABLED"], False)

        config = get_effective_xbee_config()
        self.assertIs(config["xbee_enabled"], False)
        self.assertIs(config["send_captures"], False)
        self.assertIs(config["send_alarms"], False)
        self.assertEqual(config["image_max_attempts"], 5)


if __name__ == "__main__":
    unittest.main()
