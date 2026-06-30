from __future__ import annotations

import asyncio
from types import SimpleNamespace
import unittest
from unittest import mock

from adam.camera_manager import WebcamManager
from adam.routes import health_check


class CameraPreferenceTests(unittest.TestCase):
    def test_get_preferred_camera_id_prefers_imx708(self) -> None:
        with mock.patch("adam.camera_manager.is_imx708_available", return_value=True):
            manager = WebcamManager()

        try:
            self.assertEqual(
                manager.get_preferred_camera_id([0, manager.IMX708_ID]),
                manager.IMX708_ID,
            )
        finally:
            manager.cleanup()

    def test_health_check_probe_uses_fast_candidates(self) -> None:
        manager = _FakeWebcamManager()
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(webcam_manager=manager))
        )

        response = asyncio.run(health_check(request, probe=True))

        self.assertEqual(response.status, "healthy")
        self.assertEqual(response.active_camera, manager.IMX708_ID)
        self.assertEqual(response.cameras_detected, 1)
        self.assertEqual(manager.initialized, [manager.IMX708_ID])
        self.assertEqual(manager.detect_calls, 0)


class _FakeWebcamManager:
    IMX708_ID = -100
    imx708_supported = True

    def __init__(self) -> None:
        self.camera_index = 0
        self._has_camera = False
        self.initialized: list[int] = []
        self.detect_calls = 0

    def has_camera(self) -> bool:
        return self._has_camera

    def get_candidate_cameras(self, *, fast: bool = False) -> list[int]:
        if fast:
            return [self.IMX708_ID]
        return [0, self.IMX708_ID]

    def detect_cameras(self) -> list[int]:
        self.detect_calls += 1
        return [0, self.IMX708_ID]

    def get_preferred_camera_id(self, available_cameras: list[int] | None = None) -> int:
        return self.IMX708_ID

    def initialize_camera(self, camera_id: int) -> bool:
        self.initialized.append(camera_id)
        self.camera_index = camera_id
        self._has_camera = True
        return True

    def get_single_frame(self, *, fresh: bool = False) -> bytes | None:
        return b"frame"
