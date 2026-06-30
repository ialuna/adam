from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from adam import runtime_config
from adam.motor import calibration_runtime


def _reset_runtime_cache() -> None:
    runtime_config._CACHE_MTIME = None
    runtime_config._CACHE_DATA = None


class MotorCalibrationRuntimeTests(unittest.TestCase):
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
        _reset_runtime_cache()

    def tearDown(self) -> None:
        self.env_patch.stop()
        _reset_runtime_cache()
        self.tmp_dir.cleanup()

    def test_save_and_load_motor_calibration(self) -> None:
        calibration_runtime.save_motor_calibration(
            home_raw_angle=1234,
            requested_turns=2.5,
            park_total_deg=-905.5,
            home_set_at="2026-03-25T18:00:00+00:00",
        )

        loaded = calibration_runtime.load_motor_calibration()

        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.home_raw_angle, 1234)
        self.assertEqual(loaded.requested_turns, 2.5)
        self.assertEqual(loaded.requested_total_deg, 900.0)
        self.assertEqual(loaded.park_total_deg, -905.5)
        self.assertEqual(loaded.park_turns, -2)
        self.assertAlmostEqual(loaded.park_angle_deg, 174.5, places=3)
        self.assertAlmostEqual(loaded.park_target_deg, 905.5, places=3)

    def test_load_returns_none_when_calibration_is_incomplete(self) -> None:
        runtime_config.set_runtime_params(
            {
                calibration_runtime.HOME_RAW_ANGLE_KEY: 100,
                calibration_runtime.TRAVEL_REQUESTED_TURNS_KEY: 1.0,
            },
            touch_updated_at=False,
        )

        self.assertIsNone(calibration_runtime.load_motor_calibration())

    def test_removed_recalibration_runtime_params_are_rejected(self) -> None:
        applied, errors = runtime_config.apply_runtime_updates(
            {
                "CAPTURE_MOTOR_RECALIBRATION_INTERVAL_HOURS": 24,
                "CAPTURE_MOTOR_RECALIBRATION_SKIP_BEFORE_CAPTURE_SEC": 900,
            }
        )

        self.assertEqual(applied, {})
        self.assertIn(
            "Parametro no permitido: CAPTURE_MOTOR_RECALIBRATION_INTERVAL_HOURS",
            errors,
        )
        self.assertIn(
            "Parametro no permitido: CAPTURE_MOTOR_RECALIBRATION_SKIP_BEFORE_CAPTURE_SEC",
            errors,
        )
