"""
Helper para controlar la cámara IMX708 con Picamera2.
Se expone una API mínima compatible con WebcamManager.
"""
import logging
import multiprocessing
import os
import queue
import subprocess
import threading
import time
from typing import Any, Dict, Optional

import cv2

try:
    from picamera2 import Picamera2
    from libcamera import Transform
    _IMX708_IMPORT_ERROR: Optional[Exception] = None
except ImportError as exc:  # pragma: no cover
    Picamera2 = None  # type: ignore
    Transform = None  # type: ignore
    _IMX708_IMPORT_ERROR = exc

logger = logging.getLogger(__name__)

IMX708_SPECS: Dict[str, Any] = {
    "image_sensor": "IMX708",
    "sensor_resolution": (4608, 2592),
    "still_resolution": (4608, 2592),
    "sensor_image_area_mm": (6.45, 3.63),
    "pixel_size_um": (1.4, 1.4),
    "optical_size": '1/2.43"',
    "ir_sensitivity": "Integral IR-cut Filter, visible light only",
    "lens": {
        "focus_type": "Motorized",
        "f_number": 2.2,
        "field_of_view_deg": {"diagonal": 120, "horizontal": 100, "vertical": 72},
    },
    "video_modes": {
        "standard": {
            "size": (2304, 1296),
            "fps": 56,
            "description": "2304x1296p56",
        },
        "hdr": {
            "size": (2304, 1296),
            "fps": 30,
            "hdr": True,
            "description": "2304x1296p30 HDR",
        },
        "slow_mo": {
            "size": (1536, 864),
            "fps": 120,
            "description": "1536x864p120",
        },
    },
    "interface": {"type": "MIPI CSI-2", "data_lanes": {"default": 2, "max": 4}},
    "board_size_mm": (25, 24),
    "supported_platforms": [
        "Raspberry Pi 5",
        "Raspberry Pi 4B",
        "Raspberry Pi 3B+",
        "Raspberry Pi 3",
        "Raspberry Pi 2",
        "Compute Module 3",
        "Compute Module 4",
        "Compute Module 5",
        "Zero W",
        "Zero 2 W",
    ],
}


def _still_capture_timeout_sec() -> float:
    raw = (os.getenv("IMX708_STILL_TIMEOUT_SEC") or "8").strip()
    try:
        timeout = float(raw)
    except ValueError:
        timeout = 8.0
    return max(1.0, timeout)


def _still_release_settle_sec() -> float:
    raw = (os.getenv("IMX708_STILL_RELEASE_SETTLE_SEC") or "0.5").strip()
    try:
        delay = float(raw)
    except ValueError:
        delay = 0.5
    return max(0.0, delay)


def _availability_poll_sec() -> float:
    raw = (os.getenv("IMX708_AVAILABILITY_POLL_SEC") or "0.1").strip()
    try:
        poll = float(raw)
    except ValueError:
        poll = 0.1
    return max(0.05, poll)


def _picamera_still_timeout_sec() -> float:
    raw = (
        os.getenv("IMX708_PICAMERA_STILL_TIMEOUT_SEC")
        or os.getenv("IMX708_STILL_TIMEOUT_SEC")
        or "8"
    ).strip()
    try:
        timeout = float(raw)
    except ValueError:
        timeout = 8.0
    return max(1.0, timeout)


def _probe_imx708_available(*, log_failures: bool) -> bool:
    if Picamera2 is None:
        if log_failures:
            if _IMX708_IMPORT_ERROR:
                logger.warning(
                    "IMX708 no disponible: fallo importando Picamera2/libcamera (%s)",
                    _IMX708_IMPORT_ERROR,
                )
            else:
                logger.warning("IMX708 no disponible: Picamera2 no está instalado.")
        return False

    try:
        cam = Picamera2()
        cam.close()
        return True
    except Exception as exc:  # pragma: no cover
        if log_failures:
            logger.warning("IMX708 no disponible: error inicializando Picamera2 (%s)", exc)
        else:
            logger.debug("IMX708 aún no está libre: %s", exc)
        return False


def wait_for_imx708_availability(timeout_sec: float) -> bool:
    timeout = max(0.0, float(timeout_sec))
    settle_sec = _still_release_settle_sec()
    if settle_sec > 0:
        time.sleep(settle_sec)

    deadline = time.monotonic() + timeout
    while True:
        if _probe_imx708_available(log_failures=False):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_availability_poll_sec())


def capture_still_via_rpicam(
    path: str,
    *,
    size: tuple[int, int],
    jpeg_quality: int = 90,
    timeout_sec: float | None = None,
) -> str:
    width, height = size
    quality = max(10, min(100, int(jpeg_quality)))
    timeout = _still_capture_timeout_sec() if timeout_sec is None else max(1.0, float(timeout_sec))
    cmd = [
        os.getenv("IMX708_STILL_BIN", "rpicam-still"),
        "--immediate",
        "--nopreview",
        "--hflip",
        "--vflip",
        "--encoding",
        "jpg",
        "--quality",
        str(quality),
        "--width",
        str(int(width)),
        "--height",
        str(int(height)),
        "--timeout",
        "250",
        "--output",
        path,
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"rpicam-still agotó timeout tras {timeout:.1f}s") from exc
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        if stderr:
            raise RuntimeError(f"rpicam-still falló ({exc.returncode}): {stderr}") from exc
        raise RuntimeError(f"rpicam-still falló ({exc.returncode})") from exc
    return path


def _capture_still_via_picamera2_worker(
    path: str,
    config: Optional[Dict[str, Any]],
    video_mode: str,
    result_queue: Any,
) -> None:
    try:
        camera = Imx708Camera(config=config, video_mode=video_mode)
        try:
            camera.capture_still(path)
        finally:
            camera.close()
        result_queue.put(("ok", path))
    except Exception as exc:  # pragma: no cover - exercised via parent wrapper
        result_queue.put(("error", str(exc)))


def capture_still_via_picamera2(
    path: str,
    *,
    config: Optional[Dict[str, Any]] = None,
    video_mode: str = "standard",
    timeout_sec: float | None = None,
) -> str:
    timeout = _picamera_still_timeout_sec() if timeout_sec is None else max(1.0, float(timeout_sec))
    ctx = multiprocessing.get_context("spawn")
    result_queue = ctx.Queue()
    process = ctx.Process(
        target=_capture_still_via_picamera2_worker,
        args=(path, config, video_mode, result_queue),
    )
    try:
        process.start()
        process.join(timeout)
        if process.is_alive():
            process.terminate()
            process.join(1.0)
            if process.is_alive():
                process.kill()
                process.join(1.0)
            raise RuntimeError(f"Picamera2 still agotó timeout tras {timeout:.1f}s")

        try:
            status, detail = result_queue.get_nowait()
        except queue.Empty:
            status, detail = ("ok", path) if os.path.exists(path) else ("error", "sin respuesta")
    finally:
        result_queue.close()
        result_queue.join_thread()

    if status != "ok":
        raise RuntimeError(f"Picamera2 still falló: {detail}")
    return str(detail)


class Imx708Camera:
    """Wrapper muy básico sobre Picamera2 para capturas y streaming."""

    def __init__(self, config: Optional[Dict[str, Any]] = None, video_mode: str = "standard"):
        if Picamera2 is None:
            raise RuntimeError("Picamera2 no está instalado.")
        self.specs = config or IMX708_SPECS
        self.video_mode = (
            video_mode if video_mode in self.specs.get("video_modes", {}) else "standard"
        )
        video_spec = self.specs["video_modes"][self.video_mode]
        stream_size = tuple(video_spec["size"])
        still_size = tuple(self.specs.get("still_resolution", (4608, 2592)))

        self.picam2 = Picamera2()
        self.stream_config = self.picam2.create_video_configuration(
            main={"size": stream_size},
            controls=self._build_video_controls(video_spec),
            transform=Transform(hflip=1, vflip=1) if Transform else None,
        )
        self.still_config = self.picam2.create_still_configuration(
            main={"size": still_size},
            transform=Transform(hflip=1, vflip=1) if Transform else None,
        )
        self.streaming = False
        self.frame_lock = threading.Lock()
        self.last_frame_bytes: Optional[bytes] = None

    @staticmethod
    def _build_video_controls(video_spec: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        fps = video_spec.get("fps")
        if not fps:
            return None
        frame_duration_us = max(1, int(1_000_000 / fps))
        return {"FrameDurationLimits": (frame_duration_us, frame_duration_us)}

    def start_stream(self):
        if self.streaming:
            return
        self.picam2.configure(self.stream_config)
        self.picam2.start()
        self.streaming = True
        self.picam2.post_callback = self._capture_frame

    def stop_stream(self):
        if not self.streaming:
            return
        self.picam2.post_callback = None
        self.picam2.stop()
        self.streaming = False

    def close(self):
        if self.picam2:
            try:
                if self.streaming:
                    self.stop_stream()
                self.picam2.close()
            except Exception:
                pass

    def capture_still(self, path: str = "foto_uv.jpg") -> str:
        was_streaming = self.streaming
        if was_streaming:
            self.stop_stream()
        self.clear_cached_frame()
        self.picam2.configure(self.still_config)
        try:
            self.picam2.start()
            time.sleep(0.2)
            self.picam2.capture_file(path)
        finally:
            try:
                self.picam2.stop()
            except Exception:
                pass
            self.picam2.configure(self.stream_config)
            if was_streaming:
                self.picam2.start()
                self.streaming = True
                self.picam2.post_callback = self._capture_frame
            else:
                self.streaming = False
                self.picam2.post_callback = None
        return path

    def _capture_frame(self, request):
        array = request.make_array("main")
        ok, jpeg = cv2.imencode(".jpg", array, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        if not ok:
            return
        with self.frame_lock:
            self.last_frame_bytes = jpeg.tobytes()

    def get_frame(self) -> Optional[bytes]:
        with self.frame_lock:
            return self.last_frame_bytes

    def clear_cached_frame(self) -> None:
        with self.frame_lock:
            self.last_frame_bytes = None

    def wait_for_frame(self, timeout: float = 0.5) -> Optional[bytes]:
        if timeout <= 0:
            return self.get_frame()
        deadline = time.time() + timeout
        while time.time() < deadline:
            frame = self.get_frame()
            if frame:
                return frame
            time.sleep(0.02)
        return None


def get_imx708_camera(
    config: Optional[Dict[str, Any]] = None, video_mode: str = "standard"
) -> Imx708Camera:
    return Imx708Camera(config=config, video_mode=video_mode)


def capture_uv_photo(path: str = "foto_uv.jpg") -> str:
    """Compatibilidad con el script original."""
    camera = Imx708Camera()
    try:
        return camera.capture_still(path)
    finally:
        camera.close()


def is_imx708_available() -> bool:
    """Intenta inicializar Picamera2 para verificar disponibilidad."""
    return _probe_imx708_available(log_failures=True)
