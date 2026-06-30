from __future__ import annotations

import asyncio
import datetime as dt
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

from adam import runtime_config
from adam.guardian import SensorGuardian
from adam.motor import motor as motor_api
from adam.safety import (
    get_safety_current_limit_a,
    get_safety_guardian_poll_sec,
    get_safety_guardian_trigger_count,
    get_safety_trip_state,
    reset_safety_trip,
    safety_guardian_alarm_enabled,
    trip_safety,
)
from adam.sensors.service import SensorSnapshot
from adam.tasks import capture as capture_tasks


def _reset_runtime_cache() -> None:
    runtime_config._CACHE_MTIME = None
    runtime_config._CACHE_DATA = None


class _FakeSuite:
    def __init__(self, snapshots: list[SensorSnapshot]) -> None:
        self._snapshots = list(snapshots)
        self.connected = True
        self.closed = False

    def read_snapshot(self) -> SensorSnapshot:
        if self._snapshots:
            return self._snapshots.pop(0)
        return SensorSnapshot(
            timestamp=dt.datetime.now(dt.timezone.utc),
            ads_connected=True,
            ads_address=0x48,
            voltage_raw=1.5,
            voltage=12.0,
            current_sensor_voltage=2.1,
            current=0.0,
            power=0.0,
            current_zero=2.1,
        )

    def close(self) -> None:
        self.closed = True


class SafetyTripTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.runtime_path = Path(self.tmp_dir.name) / "runtime.json"
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "ADAM_RUNTIME_CONFIG_PATH": str(self.runtime_path),
                "SAFETY_CURRENT_LIMIT_A": "3.0",
                "SAFETY_GUARDIAN_POLL_SEC": "0.5",
                "SAFETY_GUARDIAN_TRIGGER_COUNT": "3",
                "SAFETY_GUARDIAN_ALARM_ENABLED": "1",
            },
            clear=False,
        )
        self.env_patch.start()
        _reset_runtime_cache()

    def tearDown(self) -> None:
        self.env_patch.stop()
        _reset_runtime_cache()
        self.tmp_dir.cleanup()

    def test_trip_and_reset_roundtrip(self) -> None:
        activated, state = trip_safety(
            reason="overcurrent detected",
            source="sensor-guardian",
        )

        self.assertTrue(activated)
        self.assertTrue(state.active)
        self.assertEqual(state.reason, "overcurrent detected")
        self.assertEqual(state.source, "sensor-guardian")
        self.assertIsNotNone(state.tripped_at)

        active_params = (runtime_config.load_runtime_config().get("params") or {})
        self.assertTrue(active_params.get("SAFETY_TRIP_ACTIVE"))
        self.assertEqual(active_params.get("SAFETY_TRIP_REASON"), "overcurrent detected")
        self.assertEqual(active_params.get("SAFETY_TRIP_SOURCE"), "sensor-guardian")
        self.assertNotIn("SAFETY_TRIP_CURRENT_A", active_params)
        self.assertNotIn("SAFETY_TRIP_VOLTAGE_V", active_params)
        self.assertNotIn("SAFETY_TRIP_POWER_W", active_params)
        self.assertNotIn("SAFETY_TRIP_LIMIT_A", active_params)

        reset_state = reset_safety_trip()

        self.assertFalse(reset_state.active)
        self.assertIsNone(reset_state.reason)
        self.assertIsNone(reset_state.source)
        self.assertIsNone(reset_state.tripped_at)

        reset_params = (runtime_config.load_runtime_config().get("params") or {})
        self.assertIs(reset_params.get("SAFETY_TRIP_ACTIVE"), False)
        self.assertNotIn("SAFETY_TRIP_REASON", reset_params)
        self.assertNotIn("SAFETY_TRIP_SOURCE", reset_params)
        self.assertNotIn("SAFETY_TRIP_AT", reset_params)
        self.assertNotIn("SAFETY_TRIP_CURRENT_A", reset_params)
        self.assertNotIn("SAFETY_TRIP_VOLTAGE_V", reset_params)
        self.assertNotIn("SAFETY_TRIP_POWER_W", reset_params)
        self.assertNotIn("SAFETY_TRIP_LIMIT_A", reset_params)

    def test_guardian_settings_allow_runtime_override_for_limit_and_trigger_count(self) -> None:
        self.assertAlmostEqual(get_safety_current_limit_a(), 3.0, places=3)
        self.assertAlmostEqual(get_safety_guardian_poll_sec(), 0.5, places=3)
        self.assertEqual(get_safety_guardian_trigger_count(), 3)
        self.assertTrue(safety_guardian_alarm_enabled())

        applied, errors = runtime_config.apply_runtime_updates(
            {
                "SAFETY_CURRENT_LIMIT_A": 0.75,
                "SAFETY_GUARDIAN_POLL_SEC": 0.2,
                "SAFETY_GUARDIAN_TRIGGER_COUNT": 4,
                "SAFETY_GUARDIAN_ALARM_ENABLED": False,
            }
        )

        self.assertAlmostEqual(applied["SAFETY_CURRENT_LIMIT_A"], 0.75, places=3)
        self.assertEqual(applied["SAFETY_GUARDIAN_TRIGGER_COUNT"], 4)
        self.assertIn("Parametro no permitido: SAFETY_GUARDIAN_POLL_SEC", errors)
        self.assertIn("Parametro no permitido: SAFETY_GUARDIAN_ALARM_ENABLED", errors)
        self.assertAlmostEqual(get_safety_current_limit_a(), 0.75, places=3)
        self.assertAlmostEqual(get_safety_guardian_poll_sec(), 0.5, places=3)
        self.assertEqual(get_safety_guardian_trigger_count(), 4)
        self.assertTrue(safety_guardian_alarm_enabled())

    def test_runtime_update_accepts_safety_trip_active_for_reset_and_manual_trip(self) -> None:
        trip_safety(reason="guardian trip", source="sensor-guardian")

        applied, errors = runtime_config.apply_runtime_updates({"SAFETY_TRIP_ACTIVE": False})

        self.assertEqual(errors, [])
        self.assertIs(applied["SAFETY_TRIP_ACTIVE"], False)
        reset_state = get_safety_trip_state()
        self.assertFalse(reset_state.active)
        self.assertIsNone(reset_state.reason)
        self.assertIsNone(reset_state.source)
        self.assertIsNone(reset_state.tripped_at)

        reset_params = (runtime_config.load_runtime_config().get("params") or {})
        self.assertIs(reset_params.get("SAFETY_TRIP_ACTIVE"), False)
        self.assertNotIn("SAFETY_TRIP_REASON", reset_params)
        self.assertNotIn("SAFETY_TRIP_SOURCE", reset_params)
        self.assertNotIn("SAFETY_TRIP_AT", reset_params)

        applied, errors = runtime_config.apply_runtime_updates({"SAFETY_TRIP_ACTIVE": True})

        self.assertEqual(errors, [])
        self.assertIs(applied["SAFETY_TRIP_ACTIVE"], True)
        active_state = get_safety_trip_state()
        self.assertTrue(active_state.active)
        self.assertEqual(active_state.reason, "manual safety trip")
        self.assertEqual(active_state.source, "runtime-config")
        self.assertIsNotNone(active_state.tripped_at)

    def test_guardian_triggers_trip_after_consecutive_overcurrent_samples(self) -> None:
        snapshots = [
            SensorSnapshot(
                timestamp=dt.datetime.now(dt.timezone.utc),
                ads_connected=True,
                ads_address=0x48,
                voltage_raw=1.5,
                voltage=12.1,
                current_sensor_voltage=2.11,
                current=0.55,
                power=6.655,
                current_zero=2.0764,
            ),
            SensorSnapshot(
                timestamp=dt.datetime.now(dt.timezone.utc),
                ads_connected=True,
                ads_address=0x48,
                voltage_raw=1.5,
                voltage=12.1,
                current_sensor_voltage=2.12,
                current=0.57,
                power=6.897,
                current_zero=2.0764,
            ),
        ]
        fake_suite = _FakeSuite(snapshots)
        guardian = SensorGuardian(
            suite_factory=lambda refresh=False: fake_suite,
            host="http://localhost:8076",
            current_limit_a=0.5,
            trigger_count=2,
            poll_sec=0.1,
            alarm_enabled=True,
        )

        with mock.patch("adam.guardian._post_motor_stop") as stop_mock:
            with mock.patch("adam.guardian._queue_overcurrent_alarm", return_value=True) as alarm_mock:
                first = guardian.check_once()
                second = guardian.check_once()

        self.assertEqual(first.status, "over_limit")
        self.assertEqual(first.consecutive_over, 1)
        self.assertEqual(second.status, "trip_triggered")
        self.assertTrue(second.trip_activated)
        self.assertTrue(second.stop_requested)
        self.assertTrue(second.alarm_enqueued)
        stop_mock.assert_called_once()
        alarm_mock.assert_called_once()
        self.assertTrue(get_safety_trip_state().active)
        guardian.close()
        self.assertTrue(fake_suite.closed)

    def test_motor_forward_is_blocked_but_stop_remains_available(self) -> None:
        trip_safety(reason="manual safety trip", source="test")

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(
                motor_api.motor_forward(
                    motor_api.MotorCommand(speed=0.5, duration=1.0)
                )
            )

        self.assertEqual(ctx.exception.status_code, 423)

        fake_controller = mock.Mock()
        with mock.patch.object(motor_api, "_get_controller", return_value=fake_controller):
            response = asyncio.run(motor_api.motor_stop())

        self.assertEqual(response["status"], "stopped")
        fake_controller.stop.assert_called_once()

    def test_capture_tick_skips_new_work_when_safety_trip_is_active(self) -> None:
        trip_safety(reason="manual safety trip", source="test")

        result = capture_tasks.capture_tick.run(reason="unit-test")

        self.assertEqual(result, "safety_trip")


if __name__ == "__main__":
    unittest.main()
