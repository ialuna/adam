from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException

from adam.motor import motor as motor_api
from adam.cli import motor_control


class MotorControllerReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.original_controller = motor_api._controller
        self.original_stop_token = motor_api._stop_token
        motor_api._controller = None
        motor_api._stop_token = 0

    def tearDown(self) -> None:
        motor_api._controller = self.original_controller
        motor_api._stop_token = self.original_stop_token

    def test_get_controller_retries_after_transient_initialization_error(self) -> None:
        fake_controller = mock.Mock()

        with mock.patch.object(motor_api, "GPIO_IMPORT_ERROR", None):
            with mock.patch.object(
                motor_api,
                "MotorController",
                side_effect=[RuntimeError("GPIO busy"), fake_controller],
            ) as controller_ctor:
                with self.assertRaisesRegex(RuntimeError, "GPIO busy"):
                    motor_api._get_controller()

                controller = motor_api._get_controller()

        self.assertIs(controller, fake_controller)
        self.assertIs(motor_api._controller, fake_controller)
        self.assertEqual(controller_ctor.call_count, 2)

    def test_release_controller_closes_cached_controller(self) -> None:
        fake_controller = mock.Mock()
        motor_api._controller = fake_controller

        motor_api._release_controller()

        fake_controller.close.assert_called_once_with()
        self.assertIsNone(motor_api._controller)

    def test_motor_forward_releases_controller_when_drive_fails(self) -> None:
        command = motor_api.MotorCommand(speed=0.5, duration=1.0)

        with mock.patch.object(motor_api, "_ensure_motion_allowed"):
            with mock.patch.object(
                motor_api,
                "_get_controller",
                side_effect=RuntimeError("GPIO busy"),
            ):
                with mock.patch.object(motor_api, "_release_controller") as release_mock:
                    with self.assertRaises(HTTPException) as ctx:
                        asyncio.run(motor_api.motor_forward(command))

        self.assertEqual(ctx.exception.status_code, 500)
        release_mock.assert_called_once_with()

    def test_motor_stop_releases_controller(self) -> None:
        fake_controller = mock.Mock()

        with mock.patch.object(motor_api, "_get_controller", return_value=fake_controller):
            with mock.patch.object(motor_api, "_release_controller") as release_mock:
                response = asyncio.run(motor_api.motor_stop())

        self.assertEqual(response["status"], "stopped")
        fake_controller.stop.assert_called_once_with()
        release_mock.assert_called_once_with()

    def test_calibration_sequence_releases_controller(self) -> None:
        fake_controller = mock.Mock()
        fake_encoder = mock.Mock()
        fake_forward_guard = mock.Mock()
        fake_backward_guard = mock.Mock()
        zero_reading = SimpleNamespace(raw_angle=100, total_angle=0.0)
        home_result = SimpleNamespace(stop_reason="guard", encoder_reading=zero_reading)
        backward_result = SimpleNamespace(
            stop_reason="target",
            encoder_reading=SimpleNamespace(raw_angle=200, total_angle=360.0),
        )
        fake_encoder.reset_reference.return_value = zero_reading

        with mock.patch.object(motor_control, "_ensure_motion_allowed"):
            with mock.patch.object(motor_control, "_get_controller", return_value=fake_controller):
                with mock.patch.object(motor_control, "_try_open_encoder", return_value=fake_encoder):
                    with mock.patch.object(
                        motor_control,
                        "_try_open_guard_reader",
                        return_value=fake_forward_guard,
                    ):
                        with mock.patch.object(
                            motor_control,
                            "_try_open_backward_guard_reader",
                            return_value=fake_backward_guard,
                        ):
                            with mock.patch.object(
                                motor_control,
                                "_run_direct_motion_with_feedback",
                                side_effect=[home_result, backward_result],
                            ):
                                with mock.patch.object(motor_control, "save_motor_calibration"):
                                    with mock.patch.object(
                                        motor_control,
                                        "_release_controller",
                                    ) as release_mock:
                                        result = motor_control._run_calibration_sequence(
                                            requested_turns=1.0,
                                            timeout_sec=10.0,
                                            encoder_bus=1,
                                            encoder_address=0x36,
                                            encoder_print_sec=0.5,
                                            prompt_for_turns=False,
                                        )

        self.assertAlmostEqual(result.park_total_deg, 360.0, places=3)
        fake_controller.stop.assert_called_once_with()
        fake_forward_guard.close.assert_called_once_with()
        fake_backward_guard.close.assert_called_once_with()
        fake_encoder.close.assert_called_once_with()
        release_mock.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
