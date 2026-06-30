from __future__ import annotations

import datetime as dt
import os
import queue
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from adam.camera_manager import WebcamManager
from adam import imx708 as imx708_module
from adam.sensors.as5600 import EncoderReading
from adam.tasks import capture as capture_tasks


class _FakeGuardGPIOReader:
    def __init__(self, gpio_a: int, gpio_b: int, readings: list[tuple[int, int]]) -> None:
        self.gpio_a = gpio_a
        self.gpio_b = gpio_b
        self._readings = list(readings)
        self.closed = False

    def read_values(self) -> tuple[int, int]:
        if self._readings:
            return self._readings.pop(0)
        return 0, 0

    def close(self) -> None:
        self.closed = True


class CapturePhotoRetryTests(unittest.TestCase):
    def test_capture_photo_retries_timeout_once(self) -> None:
        call_count = 0

        def fake_run(cmd, check, capture_output, text):
            nonlocal call_count
            call_count += 1
            output_path = Path(cmd[cmd.index("-o") + 1])
            if call_count == 1:
                output_path.write_bytes(b"partial")
                raise subprocess.CalledProcessError(
                    28,
                    cmd,
                    stderr="Operation timed out after 12000 milliseconds with 0 bytes received",
                )
            output_path.write_bytes(b"jpeg")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with tempfile.TemporaryDirectory() as tmp_dir:
            with mock.patch.dict(
                os.environ,
                {
                    "CAPTURE_REQUEST_TIMEOUT_RETRIES": "1",
                    "CAPTURE_REQUEST_TIMEOUT_RETRY_DELAY_SEC": "0",
                },
                clear=False,
            ):
                with mock.patch.object(capture_tasks, "_sleep") as sleep_mock:
                    with mock.patch.object(capture_tasks.subprocess, "run", side_effect=fake_run):
                        photo_path, _ = capture_tasks.capture_photo(
                            Path(tmp_dir),
                            "http://localhost:8076/api/camera/still?quality=70",
                        )
                        self.assertTrue(photo_path.exists())
                        self.assertEqual(photo_path.read_bytes(), b"jpeg")

        self.assertEqual(call_count, 2)
        sleep_mock.assert_called_once_with(0.0)

    def test_capture_photo_retries_http_500_once(self) -> None:
        call_count = 0

        def fake_run(cmd, check, capture_output, text):
            nonlocal call_count
            call_count += 1
            output_path = Path(cmd[cmd.index("-o") + 1])
            if call_count == 1:
                output_path.write_bytes(b"partial")
                raise subprocess.CalledProcessError(
                    22,
                    cmd,
                    stderr="curl: (22) The requested URL returned error: 500",
                )
            output_path.write_bytes(b"jpeg")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with tempfile.TemporaryDirectory() as tmp_dir:
            with mock.patch.dict(
                os.environ,
                {
                    "CAPTURE_REQUEST_TIMEOUT_RETRIES": "1",
                    "CAPTURE_REQUEST_TIMEOUT_RETRY_DELAY_SEC": "0",
                },
                clear=False,
            ):
                with mock.patch.object(capture_tasks, "_sleep") as sleep_mock:
                    with mock.patch.object(capture_tasks.subprocess, "run", side_effect=fake_run):
                        photo_path, _ = capture_tasks.capture_photo(
                            Path(tmp_dir),
                            "http://localhost:8076/api/camera/still?quality=70",
                        )
                        self.assertTrue(photo_path.exists())
                        self.assertEqual(photo_path.read_bytes(), b"jpeg")

        self.assertEqual(call_count, 2)
        sleep_mock.assert_called_once_with(0.0)

    def test_capture_photo_does_not_retry_non_timeout_error(self) -> None:
        call_count = 0

        def fake_run(cmd, check, capture_output, text):
            nonlocal call_count
            call_count += 1
            output_path = Path(cmd[cmd.index("-o") + 1])
            output_path.write_bytes(b"partial")
            raise subprocess.CalledProcessError(7, cmd, stderr="Failed to connect")

        with tempfile.TemporaryDirectory() as tmp_dir:
            with mock.patch.dict(
                os.environ,
                {
                    "CAPTURE_REQUEST_TIMEOUT_RETRIES": "3",
                    "CAPTURE_REQUEST_TIMEOUT_RETRY_DELAY_SEC": "0",
                },
                clear=False,
            ):
                with mock.patch.object(capture_tasks.subprocess, "run", side_effect=fake_run):
                    with self.assertRaisesRegex(RuntimeError, r"código 7"):
                        capture_tasks.capture_photo(
                            Path(tmp_dir),
                            "http://localhost:8076/api/camera/still?quality=70",
                        )

        self.assertEqual(call_count, 1)


class CaptureSingleImageRecoveryTests(unittest.TestCase):
    def test_camera_available_skips_probe_when_health_probe_disabled(self) -> None:
        with mock.patch.dict(os.environ, {"HEALTH_PROBE_CAPTURE": "0"}, clear=False):
            with mock.patch.object(
                capture_tasks,
                "_fetch_camera_health",
                return_value={
                    "cameras_detected": 1,
                    "active_camera": None,
                    "camera_ready": None,
                },
            ) as fetch_mock:
                result = capture_tasks._camera_available("http://localhost:8076")

        self.assertTrue(result)
        fetch_mock.assert_called_once_with("http://localhost:8076", probe=False)

    def test_camera_available_uses_probe_when_health_probe_enabled(self) -> None:
        with mock.patch.dict(os.environ, {"HEALTH_PROBE_CAPTURE": "1"}, clear=False):
            with mock.patch.object(
                capture_tasks,
                "_fetch_camera_health",
                return_value={
                    "cameras_detected": 1,
                    "active_camera": -100,
                    "camera_ready": True,
                },
            ) as fetch_mock:
                result = capture_tasks._camera_available("http://localhost:8076")

        self.assertTrue(result)
        fetch_mock.assert_called_once_with("http://localhost:8076", probe=True)

    def test_capture_single_image_skips_motor_when_still_preflight_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            with mock.patch.dict(
                os.environ,
                {
                    "CAPTURE_OUTPUT_DIR": tmp_dir,
                    "CAPTURE_MOTOR_FORWARD_DURATION": "1",
                    "CAPTURE_MOTOR_BACKWARD_DURATION": "1",
                },
                clear=False,
            ):
                with mock.patch.object(capture_tasks, "_acquire_motor_lock", return_value=True):
                    with mock.patch.object(capture_tasks, "_release_motor_lock"):
                        with mock.patch.object(capture_tasks, "_set_last_attempt_at"):
                            with mock.patch.object(capture_tasks, "_abort_for_safety_trip", return_value=None):
                                with mock.patch.object(capture_tasks, "_camera_available", return_value=True):
                                    with mock.patch.object(capture_tasks, "_camera_still_preflight_ok", return_value=False):
                                        with mock.patch.object(capture_tasks, "_enqueue_camera_alarm", return_value=True):
                                            with mock.patch.object(
                                                capture_tasks, "_run_forward_with_gpio_guard"
                                            ) as forward_mock:
                                                result = capture_tasks.capture_single_image.run()

        self.assertEqual(result, "skipped: camera still unavailable")
        forward_mock.assert_not_called()

    def test_capture_single_image_records_attempt_when_motor_lock_is_busy(self) -> None:
        with mock.patch.object(capture_tasks, "_set_last_attempt_at") as last_attempt_mock:
            with mock.patch.object(capture_tasks, "_acquire_motor_lock", return_value=False):
                with mock.patch.object(capture_tasks, "_release_motor_lock"):
                    result = capture_tasks.capture_single_image.run()

        self.assertEqual(result, "busy: motor lock")
        last_attempt_mock.assert_called_once()

    def test_capture_single_image_runs_backward_when_capture_fails_after_forward(self) -> None:
        forward_result = capture_tasks.MotorMotionResult(
            stop_reason="timeout",
            actual_duration=1.25,
            guard_values=None,
            encoder_reading=None,
            encoder_fallback_used=False,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            with mock.patch.dict(
                os.environ,
                {
                    "CAPTURE_OUTPUT_DIR": tmp_dir,
                    "CAPTURE_MOTOR_FORWARD_DURATION": "1.5",
                    "CAPTURE_MOTOR_BACKWARD_DURATION": "1.5",
                    "CAPTURE_MOTOR_WAIT_AFTER_FORWARD": "0",
                    "CAPTURE_MOTOR_WAIT_BEFORE_BACKWARD": "0",
                },
                clear=False,
            ):
                with mock.patch.object(capture_tasks, "_acquire_motor_lock", return_value=True):
                    with mock.patch.object(capture_tasks, "_release_motor_lock"):
                        with mock.patch.object(capture_tasks, "_abort_for_safety_trip", return_value=None):
                            with mock.patch.object(capture_tasks, "_camera_available", return_value=True):
                                with mock.patch.object(capture_tasks, "_camera_still_preflight_ok", return_value=True):
                                    with mock.patch.object(capture_tasks, "load_motor_calibration", return_value=None):
                                        with mock.patch.object(capture_tasks, "_set_last_attempt_at"):
                                            with mock.patch.object(
                                                capture_tasks,
                                                "_run_forward_with_gpio_guard",
                                                return_value=forward_result,
                                            ) as forward_mock:
                                                with mock.patch.object(
                                                    capture_tasks,
                                                    "capture_photo",
                                                    side_effect=RuntimeError("curl falló (código 22)"),
                                                ):
                                                    with mock.patch.object(
                                                        capture_tasks,
                                                        "_run_backward_with_gpio_guard",
                                                        return_value=forward_result,
                                                    ) as backward_mock:
                                                        with self.assertRaisesRegex(RuntimeError, r"código 22"):
                                                            capture_tasks.capture_single_image.run()

        forward_mock.assert_called_once()
        backward_mock.assert_called_once()

    def test_capture_single_image_retries_when_capture_is_below_size_band(self) -> None:
        captured_at = dt.datetime(2026, 4, 10, 10, 16, 47, tzinfo=dt.timezone.utc)
        payload_sizes = [5, 50]
        attempt_counter = {"value": 0}
        persisted_paths: list[Path] = []
        forward_result = capture_tasks.MotorMotionResult(
            stop_reason="timeout",
            actual_duration=0.0,
            guard_values=None,
            encoder_reading=None,
            encoder_fallback_used=False,
        )

        def fake_capture_photo(output_dir: Path, url: str) -> tuple[Path, dt.datetime]:
            attempt_counter["value"] += 1
            current_size = payload_sizes.pop(0)
            photo_path = output_dir / f"attempt_{attempt_counter['value']}.jpg"
            photo_path.write_bytes(b"x" * current_size)
            return photo_path, captured_at

        def fake_persist_capture_metadata(*, photo_path: Path, **kwargs):
            persisted_paths.append(photo_path)
            return None

        with tempfile.TemporaryDirectory() as tmp_dir:
            with mock.patch.dict(
                os.environ,
                {
                    "CAPTURE_OUTPUT_DIR": tmp_dir,
                    "CAPTURE_MOTOR_FORWARD_DURATION": "0",
                    "CAPTURE_MOTOR_BACKWARD_DURATION": "0",
                    "CAPTURE_MOTOR_WAIT_AFTER_FORWARD": "0",
                    "CAPTURE_MOTOR_WAIT_BEFORE_BACKWARD": "0",
                    "CAPTURE_VALIDATION_MIN_BYTES": "20",
                    "CAPTURE_VALIDATION_MAX_BYTES": "200",
                    "CAPTURE_VALIDATION_RETRIES": "2",
                    "CAPTURE_VALIDATION_RETRY_DELAY_SEC": "0",
                },
                clear=False,
            ):
                with mock.patch.object(capture_tasks, "_capture_store_format", return_value="jpeg"):
                    with mock.patch.object(capture_tasks, "_acquire_motor_lock", return_value=True):
                        with mock.patch.object(capture_tasks, "_release_motor_lock"):
                            with mock.patch.object(capture_tasks, "_set_last_attempt_at"):
                                with mock.patch.object(capture_tasks, "_abort_for_safety_trip", return_value=None):
                                    with mock.patch.object(capture_tasks, "_camera_available", return_value=True):
                                        with mock.patch.object(capture_tasks, "_camera_still_preflight_ok", return_value=True):
                                            with mock.patch.object(capture_tasks, "load_motor_calibration", return_value=None):
                                                with mock.patch.object(
                                                    capture_tasks,
                                                    "_run_forward_with_gpio_guard",
                                                    return_value=forward_result,
                                                ):
                                                    with mock.patch.object(
                                                        capture_tasks,
                                                        "_run_backward_motion",
                                                        return_value=None,
                                                    ):
                                                        with mock.patch.object(capture_tasks, "capture_photo", side_effect=fake_capture_photo) as capture_mock:
                                                            with mock.patch.object(
                                                                capture_tasks,
                                                                "_persist_capture_metadata",
                                                                side_effect=fake_persist_capture_metadata,
                                                            ) as persist_mock:
                                                                result = capture_tasks.capture_single_image.run()
                                                                result_path = Path(result)
                                                                result_bytes = result_path.read_bytes()
                                                                invalid_first_exists = (Path(tmp_dir) / "attempt_1.jpg").exists()

        self.assertEqual(capture_mock.call_count, 2)
        self.assertEqual(persist_mock.call_count, 1)
        self.assertEqual(len(persisted_paths), 1)
        self.assertEqual(result_bytes, b"x" * 50)
        self.assertFalse(invalid_first_exists)

    def test_capture_single_image_skips_when_capture_stays_above_size_band(self) -> None:
        captured_at = dt.datetime(2026, 4, 10, 10, 47, 42, tzinfo=dt.timezone.utc)
        attempt_counter = {"value": 0}
        forward_result = capture_tasks.MotorMotionResult(
            stop_reason="timeout",
            actual_duration=0.0,
            guard_values=None,
            encoder_reading=None,
            encoder_fallback_used=False,
        )

        def fake_capture_photo(output_dir: Path, url: str) -> tuple[Path, dt.datetime]:
            attempt_counter["value"] += 1
            photo_path = output_dir / f"attempt_{attempt_counter['value']}.jpg"
            photo_path.write_bytes(b"x" * 500)
            return photo_path, captured_at

        with tempfile.TemporaryDirectory() as tmp_dir:
            with mock.patch.dict(
                os.environ,
                {
                    "CAPTURE_OUTPUT_DIR": tmp_dir,
                    "CAPTURE_MOTOR_FORWARD_DURATION": "0",
                    "CAPTURE_MOTOR_BACKWARD_DURATION": "0",
                    "CAPTURE_MOTOR_WAIT_AFTER_FORWARD": "0",
                    "CAPTURE_MOTOR_WAIT_BEFORE_BACKWARD": "0",
                    "CAPTURE_VALIDATION_MIN_BYTES": "20",
                    "CAPTURE_VALIDATION_MAX_BYTES": "200",
                    "CAPTURE_VALIDATION_RETRIES": "2",
                    "CAPTURE_VALIDATION_RETRY_DELAY_SEC": "0",
                },
                clear=False,
            ):
                with mock.patch.object(capture_tasks, "_capture_store_format", return_value="jpeg"):
                    with mock.patch.object(capture_tasks, "_acquire_motor_lock", return_value=True):
                        with mock.patch.object(capture_tasks, "_release_motor_lock"):
                            with mock.patch.object(capture_tasks, "_set_last_attempt_at"):
                                with mock.patch.object(capture_tasks, "_abort_for_safety_trip", return_value=None):
                                    with mock.patch.object(capture_tasks, "_camera_available", return_value=True):
                                        with mock.patch.object(capture_tasks, "_camera_still_preflight_ok", return_value=True):
                                            with mock.patch.object(capture_tasks, "load_motor_calibration", return_value=None):
                                                with mock.patch.object(
                                                    capture_tasks,
                                                    "_run_forward_with_gpio_guard",
                                                    return_value=forward_result,
                                                ):
                                                    with mock.patch.object(
                                                        capture_tasks,
                                                        "_run_backward_motion",
                                                        return_value=None,
                                                    ):
                                                        with mock.patch.object(capture_tasks, "capture_photo", side_effect=fake_capture_photo) as capture_mock:
                                                            with mock.patch.object(
                                                                capture_tasks,
                                                                "_persist_capture_metadata",
                                                            ) as persist_mock:
                                                                result = capture_tasks.capture_single_image.run()
                                                                remaining_files = sorted(Path(tmp_dir).glob("attempt_*.jpg"))

        self.assertEqual(result, "skipped: capture out of band")
        self.assertEqual(capture_mock.call_count, 3)
        persist_mock.assert_not_called()
        self.assertEqual(remaining_files, [])


class _BlockingPicamera:
    def __init__(self) -> None:
        self.wait_entered = threading.Event()
        self.allow_wait = threading.Event()
        self.capture_started = threading.Event()
        self.stop_calls = 0
        self.close_calls = 0

    def clear_cached_frame(self) -> None:
        return None

    def start_stream(self) -> None:
        return None

    def stop_stream(self) -> None:
        self.stop_calls += 1

    def wait_for_frame(self, timeout: float = 0.0) -> bytes | None:
        self.wait_entered.set()
        if not self.allow_wait.wait(timeout=1.0):
            return None
        return b"frame"

    def capture_still(self, path: str) -> str:
        self.capture_started.set()
        Path(path).write_bytes(b"jpeg")
        return path

    def get_frame(self) -> None:
        return None

    def close(self) -> None:
        self.close_calls += 1


class _FakeResultQueue:
    def __init__(self, items: list[tuple[str, str]] | None = None) -> None:
        self.items = list(items or [])
        self.closed = False
        self.joined = False

    def put(self, item: tuple[str, str]) -> None:
        self.items.append(item)

    def get_nowait(self) -> tuple[str, str]:
        if not self.items:
            raise queue.Empty
        return self.items.pop(0)

    def close(self) -> None:
        self.closed = True

    def join_thread(self) -> None:
        self.joined = True


class _FakeProcess:
    def __init__(self, *, alive_after_join: bool = False) -> None:
        self._alive = alive_after_join
        self.started = False
        self.terminated = False
        self.killed = False

    def start(self) -> None:
        self.started = True

    def join(self, timeout: float | None = None) -> None:
        return None

    def is_alive(self) -> bool:
        return self._alive

    def terminate(self) -> None:
        self.terminated = True
        self._alive = False

    def kill(self) -> None:
        self.killed = True
        self._alive = False


class _FakeMpContext:
    def __init__(
        self,
        *,
        queue_items: list[tuple[str, str]] | None = None,
        alive_after_join: bool = False,
    ) -> None:
        self.result_queue = _FakeResultQueue(queue_items)
        self.process = _FakeProcess(alive_after_join=alive_after_join)

    def Queue(self) -> _FakeResultQueue:
        return self.result_queue

    def Process(self, target, args) -> _FakeProcess:
        return self.process


class Imx708StillCliTests(unittest.TestCase):
    def test_capture_still_via_rpicam_invokes_subprocess_with_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            output_path = Path(tmp_dir) / "still.jpg"
            with mock.patch.dict(os.environ, {"IMX708_STILL_TIMEOUT_SEC": "6"}, clear=False):
                with mock.patch.object(imx708_module.subprocess, "run") as run_mock:
                    result = imx708_module.capture_still_via_rpicam(
                        str(output_path),
                        size=(4608, 2592),
                        jpeg_quality=70,
                    )

        self.assertEqual(result, str(output_path))
        run_mock.assert_called_once()
        cmd = run_mock.call_args.args[0]
        self.assertEqual(cmd[0], "rpicam-still")
        self.assertIn("--immediate", cmd)
        self.assertIn("--nopreview", cmd)
        self.assertIn("--hflip", cmd)
        self.assertIn("--vflip", cmd)
        self.assertIn("--quality", cmd)
        self.assertIn("--output", cmd)
        self.assertEqual(run_mock.call_args.kwargs["timeout"], 6.0)

    def test_capture_still_via_picamera2_uses_subprocess_timeout_wrapper(self) -> None:
        fake_ctx = _FakeMpContext(queue_items=[("ok", "/tmp/still.jpg")])

        with mock.patch.object(imx708_module.multiprocessing, "get_context", return_value=fake_ctx):
            result = imx708_module.capture_still_via_picamera2("/tmp/still.jpg", timeout_sec=4)

        self.assertEqual(result, "/tmp/still.jpg")
        self.assertTrue(fake_ctx.process.started)
        self.assertTrue(fake_ctx.result_queue.closed)
        self.assertTrue(fake_ctx.result_queue.joined)

    def test_capture_still_via_picamera2_times_out_cleanly(self) -> None:
        fake_ctx = _FakeMpContext(alive_after_join=True)

        with mock.patch.object(imx708_module.multiprocessing, "get_context", return_value=fake_ctx):
            with self.assertRaisesRegex(RuntimeError, r"agotó timeout"):
                imx708_module.capture_still_via_picamera2("/tmp/still.jpg", timeout_sec=2)

        self.assertTrue(fake_ctx.process.started)
        self.assertTrue(fake_ctx.process.terminated)


class WebcamManagerSerializationTests(unittest.TestCase):
    def test_capture_still_waits_for_fresh_probe_on_imx708(self) -> None:
        with mock.patch("adam.camera_manager.is_imx708_available", return_value=False):
            manager = WebcamManager()

        fake_picamera = _BlockingPicamera()
        manager.camera_index = manager.IMX708_ID
        manager.picamera = fake_picamera
        manager.stream_enabled = False
        manager.is_streaming = False

        results: dict[str, bytes | None] = {}
        errors: list[Exception] = []

        def run_probe() -> None:
            try:
                results["frame"] = manager.get_single_frame(fresh=True)
            except Exception as exc:
                errors.append(exc)

        def run_still() -> None:
            try:
                with mock.patch.object(manager, "ensure_camera_open", return_value=True):
                    with mock.patch("adam.camera_manager.wait_for_imx708_availability", return_value=True):
                        with mock.patch(
                            "adam.camera_manager.capture_still_via_rpicam",
                            side_effect=lambda path, *, size, jpeg_quality, timeout_sec=None: (
                                fake_picamera.capture_started.set(),
                                Path(path).write_bytes(b"jpeg"),
                                path,
                            )[-1],
                        ):
                            results["still"] = manager.capture_still()
            except Exception as exc:
                errors.append(exc)

        probe_thread = threading.Thread(target=run_probe)
        still_thread = threading.Thread(target=run_still)

        probe_thread.start()
        self.assertTrue(fake_picamera.wait_entered.wait(timeout=1.0))

        still_thread.start()
        self.assertFalse(fake_picamera.capture_started.wait(timeout=0.2))

        fake_picamera.allow_wait.set()

        probe_thread.join(timeout=1.0)
        still_thread.join(timeout=1.0)

        self.assertFalse(probe_thread.is_alive())
        self.assertFalse(still_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results["frame"], b"frame")
        self.assertEqual(results["still"], b"jpeg")
        self.assertTrue(fake_picamera.capture_started.is_set())

    def test_capture_still_retries_and_reopens_imx708_after_timeout(self) -> None:
        with mock.patch("adam.camera_manager.is_imx708_available", return_value=False):
            manager = WebcamManager()

        fake_picamera = _BlockingPicamera()
        manager.camera_index = manager.IMX708_ID
        manager.backend = "picamera"
        manager.picamera = fake_picamera
        manager.stream_enabled = False
        manager.is_streaming = False

        attempts = 0
        reopen_calls = 0

        def fake_capture(path: str, *, size, jpeg_quality: int, timeout_sec=None) -> str:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("rpicam-still agotó timeout")
            Path(path).write_bytes(b"jpeg")
            return path

        def fake_ensure_camera_open() -> bool:
            nonlocal reopen_calls
            reopen_calls += 1
            return True

        with mock.patch.dict(os.environ, {"IMX708_STILL_RETRY_COUNT": "1"}, clear=False):
            with mock.patch.object(manager, "ensure_camera_open", side_effect=fake_ensure_camera_open):
                with mock.patch("adam.camera_manager.wait_for_imx708_availability", return_value=True):
                    with mock.patch("adam.camera_manager.capture_still_via_rpicam", side_effect=fake_capture):
                        payload = manager.capture_still(jpeg_quality=70)

        self.assertEqual(payload, b"jpeg")
        self.assertEqual(attempts, 2)
        self.assertEqual(fake_picamera.close_calls, 1)
        self.assertGreaterEqual(reopen_calls, 1)

    def test_capture_still_falls_back_to_picamera_when_rpicam_exhausted(self) -> None:
        with mock.patch("adam.camera_manager.is_imx708_available", return_value=False):
            manager = WebcamManager()

        fake_picamera = _BlockingPicamera()
        manager.camera_index = manager.IMX708_ID
        manager.backend = "picamera"
        manager.picamera = fake_picamera
        manager.stream_enabled = False
        manager.is_streaming = False

        reopen_calls = 0

        def fake_ensure_camera_open() -> bool:
            nonlocal reopen_calls
            reopen_calls += 1
            return True

        def fake_picamera_fallback(path: str, *, config=None, video_mode: str = "standard") -> str:
            Path(path).write_bytes(b"jpeg")
            return path

        with mock.patch.dict(os.environ, {"IMX708_STILL_RETRY_COUNT": "0"}, clear=False):
            with mock.patch.object(manager, "ensure_camera_open", side_effect=fake_ensure_camera_open):
                with mock.patch("adam.camera_manager.wait_for_imx708_availability", return_value=True):
                    with mock.patch(
                        "adam.camera_manager.capture_still_via_rpicam",
                        side_effect=RuntimeError("rpicam-still agotó timeout"),
                    ):
                        with mock.patch(
                            "adam.camera_manager.capture_still_via_picamera2",
                            side_effect=fake_picamera_fallback,
                        ) as fallback_mock:
                            payload = manager.capture_still(jpeg_quality=70)

        self.assertEqual(payload, b"jpeg")
        fallback_mock.assert_called_once()
        self.assertEqual(fake_picamera.close_calls, 1)
        self.assertGreaterEqual(reopen_calls, 1)

    def test_capture_still_uses_cold_imx708_path_without_opening_camera(self) -> None:
        with mock.patch("adam.camera_manager.is_imx708_available", return_value=False):
            manager = WebcamManager()

        manager.camera_index = manager.IMX708_ID
        manager.backend = "picamera"
        manager.picamera = None
        manager.stream_enabled = False
        manager.is_streaming = False

        with mock.patch.dict(os.environ, {"IMX708_COLD_CAPTURE": "1"}, clear=False):
            with mock.patch.object(manager, "ensure_camera_open") as ensure_mock:
                with mock.patch(
                    "adam.camera_manager.capture_still_via_rpicam",
                    side_effect=lambda path, *, size, jpeg_quality, timeout_sec=None: (
                        Path(path).write_bytes(b"jpeg"),
                        path,
                    )[-1],
                ):
                    payload = manager.capture_still(jpeg_quality=70)

        self.assertEqual(payload, b"jpeg")
        ensure_mock.assert_not_called()

    def test_get_camera_info_returns_imx708_metadata_when_idle(self) -> None:
        with mock.patch("adam.camera_manager.is_imx708_available", return_value=True):
            manager = WebcamManager()

        manager.prepare_imx708_idle()
        info = manager.get_camera_info()

        self.assertEqual(info["camera_index"], manager.IMX708_ID)
        self.assertEqual(info["backend"], "picamera")
        self.assertFalse(info["is_open"])
        self.assertEqual(info["imx708_mode"], manager.imx708_mode)


class CaptureMotorGuardTests(unittest.TestCase):
    def test_run_forward_with_gpio_guard_stops_when_any_gpio_high(self) -> None:
        guard = _FakeGuardGPIOReader(22, 27, [(0, 0), (1, 0)])

        with mock.patch.object(capture_tasks, "_try_open_guard_reader", return_value=guard):
            with mock.patch.object(capture_tasks, "_motor_guard_poll_setting", return_value=0.0):
                with mock.patch.object(capture_tasks, "safety_trip_active", return_value=False):
                    with mock.patch.object(capture_tasks.time, "sleep", return_value=None):
                        with mock.patch.object(capture_tasks, "trigger_motor") as trigger_motor_mock:
                            with mock.patch.object(capture_tasks, "trigger_motor_stop") as stop_mock:
                                result = capture_tasks._run_forward_with_gpio_guard(
                                    "http://localhost:8076",
                                    0.8,
                                    5.0,
                                )

        trigger_motor_mock.assert_called_once_with("http://localhost:8076", "forward", 0.8, 5.0)
        stop_mock.assert_called_once_with("http://localhost:8076")
        self.assertEqual(result.stop_reason, "guard")
        self.assertGreaterEqual(result.actual_duration, 0.0)
        self.assertLessEqual(result.actual_duration, 5.0)
        self.assertTrue(guard.closed)

    def test_run_backward_with_gpio_guard_stops_when_any_gpio_low(self) -> None:
        guard = _FakeGuardGPIOReader(5, 6, [(1, 1), (0, 1)])

        with mock.patch.object(capture_tasks, "_try_open_backward_guard_reader", return_value=guard):
            with mock.patch.object(capture_tasks, "_backward_guard_poll_setting", return_value=0.0):
                with mock.patch.object(capture_tasks, "safety_trip_active", return_value=False):
                    with mock.patch.object(capture_tasks.time, "sleep", return_value=None):
                        with mock.patch.object(capture_tasks, "trigger_motor") as trigger_motor_mock:
                            with mock.patch.object(capture_tasks, "trigger_motor_stop") as stop_mock:
                                result = capture_tasks._run_backward_with_gpio_guard(
                                    "http://localhost:8076",
                                    0.8,
                                    5.0,
                                )

        trigger_motor_mock.assert_called_once_with("http://localhost:8076", "backward", 0.8, 5.0)
        stop_mock.assert_called_once_with("http://localhost:8076")
        self.assertEqual(result.stop_reason, "guard")
        self.assertGreaterEqual(result.actual_duration, 0.0)
        self.assertLessEqual(result.actual_duration, 5.0)
        self.assertTrue(guard.closed)

    def test_run_backward_with_gpio_guard_without_guard_waits_until_timeout(self) -> None:
        with mock.patch.object(capture_tasks, "_try_open_backward_guard_reader", return_value=None):
            with mock.patch.object(capture_tasks, "safety_trip_active", return_value=False):
                with mock.patch.object(capture_tasks, "trigger_motor") as trigger_motor_mock:
                    with mock.patch.object(capture_tasks, "trigger_motor_stop") as stop_mock:
                        result = capture_tasks._run_backward_with_gpio_guard(
                            "http://localhost:8076",
                            0.8,
                            0.01,
                        )

        trigger_motor_mock.assert_called_once_with("http://localhost:8076", "backward", 0.8, 0.01)
        stop_mock.assert_called_once_with("http://localhost:8076")
        self.assertEqual(result.stop_reason, "timeout")
        self.assertGreaterEqual(result.actual_duration, 0.0)


class CaptureMotorEncoderLoggingTests(unittest.TestCase):
    def test_format_encoder_progress_includes_angle_turns_and_total(self) -> None:
        text = capture_tasks._format_encoder_progress(
            EncoderReading(raw_angle=1234, angle_deg=12.34, turn_count=2, total_angle=732.34)
        )

        self.assertEqual(
            text,
            "Encoder: angulo=  12.34 deg | vueltas=    2 | angulo total=   732.34 deg",
        )

    def test_motion_status_message_combines_guard_and_encoder(self) -> None:
        guard = _FakeGuardGPIOReader(22, 27, [])
        text = capture_tasks._motion_status_message(
            "GPIO guard de avance",
            guard=guard,
            guard_values=(0, 1),
            encoder_reading=EncoderReading(raw_angle=1234, angle_deg=12.34, turn_count=2, total_angle=732.34),
            initial=False,
        )

        self.assertEqual(
            text,
            (
                "GPIO guard de avance | GPIO 22=0, GPIO 27=1 | "
                "Encoder: angulo=  12.34 deg | vueltas=    2 | angulo total=   732.34 deg"
            ),
        )


if __name__ == "__main__":
    unittest.main()
