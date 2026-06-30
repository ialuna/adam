import copy
import cv2
import logging
import os
import platform
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    from .imx708 import (
        IMX708_SPECS,
        capture_still_via_rpicam,
        capture_still_via_picamera2,
        get_imx708_camera,
        is_imx708_available,
        wait_for_imx708_availability,
    )
except Exception:  # pragma: no cover
    get_imx708_camera = None  # type: ignore
    capture_still_via_rpicam = None  # type: ignore
    capture_still_via_picamera2 = None  # type: ignore
    IMX708_SPECS: Dict[str, Any] = {}
    wait_for_imx708_availability = None  # type: ignore

    def is_imx708_available() -> bool:
        return False

from .config_loader import load_yaml_config, merge_nested_dict

logger = logging.getLogger(__name__)


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _imx708_still_retry_count() -> int:
    raw = (os.getenv("IMX708_STILL_RETRY_COUNT") or "0").strip()
    try:
        retries = int(raw)
    except ValueError:
        retries = 1
    return max(0, retries)


def _imx708_fresh_frame_timeout_sec() -> float:
    raw = (os.getenv("IMX708_FRESH_FRAME_TIMEOUT_SEC") or "1.5").strip()
    try:
        timeout = float(raw)
    except ValueError:
        timeout = 1.5
    return max(0.1, timeout)


def _imx708_lazy_init_enabled() -> bool:
    return _env_flag("IMX708_LAZY_INIT", True)


def _imx708_cold_capture_enabled() -> bool:
    return _env_flag("IMX708_COLD_CAPTURE", True)


class WebcamManager:
    """
    Gestor sencillo de cámara:
      - Detección básica de cámaras disponibles.
      - Selección de cámara activa.
      - Streaming en hilo separado y frame cacheado en JPEG.
      - Zoom digital (crop + resize) configurable.
      - Captura de imagen fija y modos predefinidos.

    Está pensado para cubrir exactamente lo que usan las rutas FastAPI
    y el WebSocketManager de este proyecto.
    """

    def __init__(self):
        self.current_camera: Optional[cv2.VideoCapture] = None
        self.camera_index: int = 0
        self.is_streaming: bool = False
        self.capture_thread: Optional[threading.Thread] = None
        self.stop_event = threading.Event()
        self.backend: str = "opencv"
        self.picamera = None
        self.IMX708_ID = -100
        self.imx708_supported = is_imx708_available()
        self.imx708_specs: Dict[str, Any] = (
            copy.deepcopy(IMX708_SPECS)
            if IMX708_SPECS
            else {
                "image_sensor": "IMX708",
                "still_resolution": (4608, 2592),
                "video_modes": {
                    "standard": {"size": (2304, 1296), "fps": 56},
                    "hdr": {"size": (2304, 1296), "fps": 30, "hdr": True},
                    "slow_mo": {"size": (1536, 864), "fps": 120},
                },
            }
        )
        self.imx708_mode: str = "standard"
        config_override = load_yaml_config("cameras/imx708.yaml")
        if config_override:
            override_copy = dict(config_override)
            yaml_mode = override_copy.pop("mode", None)
            if isinstance(yaml_mode, str) and yaml_mode.strip():
                self.imx708_mode = yaml_mode.strip()
            if override_copy:
                self.imx708_specs = merge_nested_dict(self.imx708_specs, override_copy)

        # Modos soportados
        self.MODES: Dict[str, Dict[str, Any]] = {
            "full_64mp": {"width": 9248, "height": 6944, "fps": 5, "preview": False},
            "photo_32mp": {"width": 4624, "height": 3472, "fps": 15, "preview": False},
            "fhd_60fps": {"width": 1920, "height": 1080, "fps": 60, "preview": True},
            "hd_120fps": {"width": 1280, "height": 720, "fps": 120, "preview": True},
            "preview": {"width": 1280, "height": 720, "fps": 30, "preview": True},
        }
        self._register_imx_modes()
        self.active_mode: str = "hd_120fps"

        # Configuración por defecto
        self.default_width: int = self.MODES[self.active_mode]["width"]
        self.default_height: int = self.MODES[self.active_mode]["height"]
        self.default_fps: int = self.MODES[self.active_mode]["fps"]

        # Backend preferido (no se usa agresivamente, pero se mantiene para compatibilidad)
        self._preferred_backend: Optional[int] = None

        # Info de plataforma
        self.is_windows: bool = platform.system() == "Windows"

        # Caché del último frame
        self.last_frame = None  # np.ndarray
        self.last_jpeg: Optional[bytes] = None
        self.preview_max_width = 1280
        self.preview_max_height = 720

        # Zoom digital (1.0 = sin zoom, >1.0 = acercar)
        self.zoom_factor: float = 1.0

        # Bandera para controlar generadores de streaming HTTP
        self.stream_enabled: bool = False
        self._camera_operation_lock = threading.RLock()

    # ------------------------------------------------------------------
    # Gestión de cámaras
    # ------------------------------------------------------------------

    def detect_cameras(self) -> List[int]:
        """
        Detecta cámaras disponibles probando los primeros índices.
        Implementación simple pero suficiente para la mayoría de casos.
        """
        available: List[int] = []
        logger.info("Detectando cámaras (búsqueda simple en índices 0-9)...")

        for idx in range(10):
            try:
                if self.is_windows:
                    cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW)
                else:
                    cap = cv2.VideoCapture(idx)
                if not cap or not cap.isOpened():
                    continue
                # Dejar que la cámara se estabilice un poco
                time.sleep(0.2)
                ret, frame = cap.read()
                if ret and frame is not None and frame.size > 0:
                    available.append(idx)
                    logger.info(f"Cámara detectada en índice {idx}")
                cap.release()
            except Exception as exc:
                logger.debug(f"Error detectando cámara {idx}: {exc}")
        if self.imx708_supported:
            available.append(self.IMX708_ID)
            logger.info("Cámara IMX708 (Picamera2) disponible")
        return available

    def get_camera_label(self, camera_id: int) -> str:
        return "IMX708 Picamera2" if camera_id == self.IMX708_ID else f"Camera {camera_id}"

    def _register_imx_modes(self) -> None:
        """Registra los modos de video disponibles para IMX708."""
        video_modes = self.imx708_specs.get("video_modes", {})
        if not isinstance(video_modes, dict):
            return
        for mode_name, spec in video_modes.items():
            if not isinstance(spec, dict):
                continue
            size = spec.get("size")
            if not size or len(size) < 2:
                continue
            width, height = int(size[0]), int(size[1])
            fps = int(spec.get("fps", 30))
            self.MODES[f"imx708_{mode_name}"] = {
                "width": width,
                "height": height,
                "fps": fps,
                "preview": True,
            }

    def _apply_settings(self) -> None:
        """Aplica resolución/FPS por defecto a la cámara abierta."""
        if self.backend != "opencv" or not self.current_camera:
            return
        try:
            self.current_camera.set(cv2.CAP_PROP_FRAME_WIDTH, self.default_width)
            self.current_camera.set(cv2.CAP_PROP_FRAME_HEIGHT, self.default_height)
            self.current_camera.set(cv2.CAP_PROP_FPS, self.default_fps)
        except Exception as exc:
            logger.debug(f"Error aplicando ajustes de cámara: {exc}")

    def _resolve_imx708_mode_spec(self) -> tuple[str, Optional[Dict[str, Any]]]:
        video_mode = self.imx708_mode or "standard"
        if video_mode not in self.imx708_specs.get("video_modes", {}):
            logger.warning(
                "Modo IMX708 '%s' no reconocido. Revirtiendo a 'standard'.",
                video_mode,
            )
            video_mode = "standard"
        return video_mode, self.imx708_specs.get("video_modes", {}).get(video_mode)

    def _apply_imx708_mode_defaults(self) -> str:
        video_mode, video_spec = self._resolve_imx708_mode_spec()
        self.camera_index = self.IMX708_ID
        self.backend = "picamera"
        if video_spec:
            width, height = video_spec["size"]
            self.default_width = int(width)
            self.default_height = int(height)
            self.default_fps = int(video_spec.get("fps", self.default_fps))
            self.active_mode = f"imx708_{video_mode}"
            logger.info(
                "IMX708 configurada con resolución %sx%s @ %sfps",
                self.default_width,
                self.default_height,
                self.default_fps,
            )
        return video_mode

    def prepare_imx708_idle(self) -> None:
        """Marca IMX708 como cámara preferida sin retener el dispositivo abierto."""
        self.release_camera()
        self._apply_imx708_mode_defaults()
        self.stream_enabled = False
        self.is_streaming = False
        self.last_frame = None
        self.last_jpeg = None

    def initialize_camera(self, camera_index: int = 0) -> bool:
        """
        Inicializa la cámara indicada con la configuración actual.
        """
        with self._camera_operation_lock:
            logger.info(f"Inicializando cámara {camera_index}...")
            self.stop_streaming()
            self.release_camera()

            if camera_index == self.IMX708_ID:
                return self._initialize_imx708()
            return self._initialize_opencv(camera_index)

    def _initialize_opencv(self, camera_index: int) -> bool:
        try:
            if self.is_windows:
                camera = cv2.VideoCapture(camera_index, cv2.CAP_DSHOW)
            else:
                camera = cv2.VideoCapture(camera_index)

            if not camera or not camera.isOpened():
                logger.error(f"No se pudo abrir la cámara {camera_index}")
                return False

            self.current_camera = camera
            self.backend = "opencv"
            self.camera_index = camera_index

            self._apply_settings()

            valid = False
            for _ in range(5):
                ret, frame = self.current_camera.read()
                if ret and frame is not None and frame.size > 0:
                    valid = True
                    break
                time.sleep(0.1)

            if not valid:
                logger.error(f"Cámara {camera_index} no produce frames válidos")
                self.current_camera.release()
                self.current_camera = None
                return False

            logger.info(f"Cámara {camera_index} inicializada correctamente")
            return True
        except Exception as exc:
            logger.error(f"Error inicializando cámara {camera_index}: {exc}")
            if self.current_camera:
                try:
                    self.current_camera.release()
                except Exception:
                    pass
            self.current_camera = None
            return False

    def _initialize_imx708(self) -> bool:
        if not self.imx708_supported or get_imx708_camera is None:
            logger.error("IMX708 no disponible en este sistema")
            return False
        try:
            video_mode = self._apply_imx708_mode_defaults()
            self.picamera = get_imx708_camera(
                config=self.imx708_specs, video_mode=video_mode
            )
            self.last_jpeg = None
            logger.info("Cámara IMX708 inicializada correctamente")
            return True
        except Exception as exc:
            logger.error(f"Error inicializando IMX708: {exc}")
            self.picamera = None
            self.backend = "opencv"
            return False

    def ensure_camera_open(self) -> bool:
        """Reabre la cámara si está cerrada."""
        with self._camera_operation_lock:
            if self.camera_index == self.IMX708_ID:
                if self.picamera is not None:
                    return True
                logger.info("Reiniciando cámara IMX708...")
                return self._initialize_imx708()

            if self.current_camera is not None and self.current_camera.isOpened():
                return True
            logger.info("Reabriendo cámara...")
            return self.initialize_camera(self.camera_index)

    def release_camera(self) -> None:
        """Libera la cámara (se usa en cleanup)."""
        with self._camera_operation_lock:
            if self.camera_index == self.IMX708_ID or self.backend == "picamera":
                if self.picamera:
                    try:
                        self.picamera.stop_stream()
                    except Exception:
                        pass
                    try:
                        self.picamera.close()
                    except Exception as exc:
                        logger.debug(f"Error liberando IMX708: {exc}")
                self.picamera = None
                self.backend = "opencv"
                self.stream_enabled = False
                self.is_streaming = False
                self.last_frame = None
                self.last_jpeg = None
                return

            if self.current_camera:
                try:
                    self.current_camera.release()
                except Exception as exc:
                    logger.debug(f"Error liberando cámara: {exc}")
            self.current_camera = None
            self.last_frame = None
            self.last_jpeg = None

    def has_camera(self) -> bool:
        if self.camera_index == self.IMX708_ID:
            return self.picamera is not None
        return self.current_camera is not None and self.current_camera.isOpened()

    def get_candidate_cameras(self, *, fast: bool = False) -> List[int]:
        """
        Devuelve cámaras candidatas priorizando la ya activa y la IMX708.

        `fast=True` evita el escaneo completo de índices OpenCV cuando ya existe
        una opción conocida, útil para health checks y arranque.
        """
        candidates: List[int] = []
        if self.has_camera():
            candidates.append(self.camera_index)
        if self.imx708_supported and self.IMX708_ID not in candidates:
            candidates.append(self.IMX708_ID)
        if fast:
            return candidates
        for camera_id in self.detect_cameras():
            if camera_id not in candidates:
                candidates.append(camera_id)
        return candidates

    def get_preferred_camera_id(
        self, available_cameras: Optional[List[int]] = None
    ) -> Optional[int]:
        """Resuelve la cámara preferida, alineada con el CLI."""
        cameras = (
            list(available_cameras)
            if available_cameras is not None
            else self.get_candidate_cameras()
        )
        if not cameras:
            return None
        if self.imx708_supported and self.IMX708_ID in cameras:
            return self.IMX708_ID
        if self.has_camera() and self.camera_index in cameras:
            return self.camera_index
        return cameras[0]

    # ------------------------------------------------------------------
    # Modos y selección de cámara
    # ------------------------------------------------------------------

    def get_supported_modes(self) -> Dict[str, Dict[str, Any]]:
        return self.MODES

    def set_mode(self, mode_name: str) -> bool:
        """
        Cambia el modo activo y actualiza resolución/FPS.
        Si la cámara está abierta, se vuelve a inicializar para aplicar.
        """
        if mode_name not in self.MODES:
            return False
        m = self.MODES[mode_name]
        self.active_mode = mode_name
        self.default_width = m["width"]
        self.default_height = m["height"]
        self.default_fps = m["fps"]
        logger.info(
            f"Modo de cámara cambiado a {mode_name} "
            f"({self.default_width}x{self.default_height}@{self.default_fps}fps)"
        )
        if self.camera_index != self.IMX708_ID and self.current_camera:
            self.initialize_camera(self.camera_index)
        return True

    def select_camera(
        self,
        camera_id: int,
        resolution: Optional[Tuple[int, int]] = None,
        fps: Optional[int] = None,
    ) -> bool:
        """
        Selecciona una cámara concreta, con resolución/FPS opcionales.
        """
        if resolution:
            self.default_width, self.default_height = int(resolution[0]), int(
                resolution[1]
            )
        if fps:
            self.default_fps = int(fps)
        return self.initialize_camera(camera_id)

    # ------------------------------------------------------------------
    # Zoom digital
    # ------------------------------------------------------------------

    def set_zoom(self, zoom: float) -> bool:
        """
        Establece factor de zoom digital.
        1.0 = sin zoom; valores típicos hasta ~4.0.
        """
        try:
            z = float(zoom)
        except Exception:
            return False
        if z < 1.0 or z > 4.0:
            return False
        self.zoom_factor = z
        logger.info(f"Zoom digital establecido a x{z:.2f}")
        return True

    def get_zoom(self) -> float:
        return self.zoom_factor

    def _apply_zoom(self, frame):
        """
        Aplica zoom digital al frame recortando el centro y redimensionando.
        """
        if frame is None or self.zoom_factor <= 1.0:
            return frame

        try:
            h, w = frame.shape[:2]
            z = self.zoom_factor
            crop_w = max(1, int(w / z))
            crop_h = max(1, int(h / z))
            cx, cy = w // 2, h // 2
            x1 = max(0, cx - crop_w // 2)
            y1 = max(0, cy - crop_h // 2)
            x2 = min(w, x1 + crop_w)
            y2 = min(h, y1 + crop_h)
            crop = frame[y1:y2, x1:x2]
            if crop.size == 0:
                return frame
            zoomed = cv2.resize(crop, (w, h), interpolation=cv2.INTER_LINEAR)
            return zoomed
        except Exception as exc:
            logger.debug(f"Error aplicando zoom: {exc}")
            return frame

    # ------------------------------------------------------------------
    # Streaming
    # ------------------------------------------------------------------

    def start_streaming(self) -> bool:
        """Inicia el streaming en un hilo separado."""
        with self._camera_operation_lock:
            if self.camera_index == self.IMX708_ID:
                if not self.picamera and not self.ensure_camera_open():
                    logger.error("IMX708 no disponible para streaming")
                    return False
                if self.is_streaming:
                    logger.warning("Streaming IMX708 ya activo")
                    self.stream_enabled = True
                    return True
                logger.info("Iniciando streaming IMX708...")
                self.picamera.start_stream()
                self.stream_enabled = True
                self.is_streaming = True
                return True

            if not self.ensure_camera_open():
                logger.error("No hay cámara disponible para streaming")
                return False
            if self.is_streaming:
                logger.warning("Streaming ya activo")
                self.stream_enabled = True
                return True

            logger.info("Iniciando streaming de cámara...")
            self.stop_event.clear()
            self.stream_enabled = True
            self.capture_thread = threading.Thread(
                target=self._capture_frames, daemon=True
            )
            self.capture_thread.start()
            self.is_streaming = True
            return True

    def stop_streaming(self) -> None:
        """Detiene el streaming (no libera la cámara)."""
        with self._camera_operation_lock:
            if self.camera_index == self.IMX708_ID:
                if not self.is_streaming and not self.stream_enabled:
                    return
                logger.info("Deteniendo streaming IMX708...")
                self.stream_enabled = False
                self.is_streaming = False
                if self.picamera:
                    try:
                        self.picamera.stop_stream()
                    except Exception:
                        pass
                return

            if not self.is_streaming and not self.stream_enabled:
                return
            logger.info("Deteniendo streaming de cámara...")
            self.stream_enabled = False
            self.stop_event.set()
            if self.capture_thread and self.capture_thread.is_alive():
                self.capture_thread.join(timeout=2.0)
            self.is_streaming = False

    def is_active_stream(self) -> bool:
        """Estado efectivo del streaming (bandera + hilo)."""
        return self.stream_enabled and self.is_streaming

    def _capture_frames(self) -> None:
        """Hilo productor de frames para streaming / WebSocket."""
        if self.camera_index == self.IMX708_ID:
            logger.info("Captura por hilo no utilizada para IMX708")
            self.is_streaming = False
            return
        logger.info("Hilo de captura iniciado")
        while not self.stop_event.is_set():
            if not self.current_camera or not self.current_camera.isOpened():
                logger.error("Cámara no disponible en hilo de captura")
                break
            try:
                ret, frame = self.current_camera.read()
            except Exception as exc:
                logger.error(f"Excepción capturando frame: {exc}")
                break
            if not ret or frame is None or frame.size == 0:
                time.sleep(0.05)
                continue

            frame = self._apply_zoom(frame)
            self.last_frame = frame

            try:
                h, w = frame.shape[:2]
                if w > self.preview_max_width or h > self.preview_max_height:
                    ratio = min(
                        self.preview_max_width / w, self.preview_max_height / h
                    )
                    frame_preview = cv2.resize(
                        frame,
                        (int(w * ratio), int(h * ratio)),
                        interpolation=cv2.INTER_AREA,
                    )
                else:
                    frame_preview = frame
                ok, jpeg = cv2.imencode(
                    ".jpg", frame_preview, [cv2.IMWRITE_JPEG_QUALITY, 85]
                )
                if ok:
                    self.last_jpeg = jpeg.tobytes()
            except Exception as exc:
                logger.debug(f"Error codificando JPEG: {exc}")

            time.sleep(1.0 / max(1, self.default_fps))

        self.is_streaming = False
        logger.info("Hilo de captura terminado")

    # ------------------------------------------------------------------
    # Acceso a frames
    # ------------------------------------------------------------------

    def get_encoded_frame(self) -> Optional[bytes]:
        """Retorna el último frame JPEG cacheado."""
        if self.camera_index == self.IMX708_ID and self.picamera:
            frame = self.picamera.get_frame()
            if frame:
                self.last_jpeg = frame
        return self.last_jpeg

    def get_frame(self) -> Optional[bytes]:
        """Alias para get_encoded_frame (compatibilidad)."""
        return self.get_encoded_frame()

    def get_single_frame(self, *, fresh: bool = False) -> Optional[bytes]:
        """
        Captura directa de la cámara (fallback si no hay cache).
        Devuelve JPEG.
        """
        with self._camera_operation_lock:
            if self.camera_index == self.IMX708_ID:
                frame_timeout = _imx708_fresh_frame_timeout_sec() if fresh else 0.0
                if not self.picamera and not self.ensure_camera_open():
                    return None
                if not fresh:
                    frame = self.get_encoded_frame()
                    if frame:
                        return frame
                if not self.picamera:
                    return None
                was_streaming = self.stream_enabled
                if fresh:
                    self.picamera.clear_cached_frame()
                if not was_streaming:
                    self.picamera.start_stream()
                    time.sleep(0.2)
                frame = self.picamera.wait_for_frame(timeout=frame_timeout)
                if not frame and fresh:
                    if not was_streaming:
                        try:
                            self.picamera.stop_stream()
                        except Exception:
                            pass
                    self.release_camera()
                    if not self.ensure_camera_open() or not self.picamera:
                        return None
                    was_streaming = self.stream_enabled
                    self.picamera.clear_cached_frame()
                    if not was_streaming:
                        self.picamera.start_stream()
                        time.sleep(0.2)
                    frame = self.picamera.wait_for_frame(timeout=frame_timeout)
                if not was_streaming and self.picamera:
                    try:
                        self.picamera.stop_stream()
                    except Exception:
                        pass
                if frame:
                    self.last_jpeg = frame
                return frame

            if not self.ensure_camera_open():
                return None
            if not fresh and self.last_jpeg:
                return self.last_jpeg
            try:
                ret, frame = self.current_camera.read()
                if not ret or frame is None or frame.size == 0:
                    logger.info("Frame invalido; reabriendo camara para recuperar")
                    self.last_jpeg = None
                    self.release_camera()
                    if not self.ensure_camera_open():
                        return None
                    ret, frame = self.current_camera.read()
                    if not ret or frame is None or frame.size == 0:
                        return None
                frame = self._apply_zoom(frame)
                ok, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
                if ok:
                    self.last_jpeg = jpeg.tobytes()
                    return self.last_jpeg
            except Exception as exc:
                logger.debug(f"Error en get_single_frame: {exc}")
            return None

    def capture_still(
        self, mode: Optional[str] = None, jpeg_quality: int = 90
    ) -> Optional[bytes]:
        """
        Captura de imagen estática en JPEG.
        Si se proporciona un modo, se aplica antes de capturar.
        """
        with self._camera_operation_lock:
            if self.camera_index == self.IMX708_ID:
                if capture_still_via_rpicam is None:
                    logger.error("Captura still IMX708 no disponible: helper rpicam-still no cargado")
                    return None
                was_camera_open = self.picamera is not None
                resume_stream = self.stream_enabled and self.is_streaming
                cold_capture = _imx708_cold_capture_enabled() and not was_camera_open and not resume_stream
                if not cold_capture and not self.picamera and not self.ensure_camera_open():
                    return None
                total_attempts = _imx708_still_retry_count() + 1
                still_size = tuple(self.imx708_specs.get("still_resolution", (4608, 2592)))
                tmp = tempfile.NamedTemporaryFile(suffix=".jpg", delete=False)
                tmp_path = tmp.name
                tmp.close()
                try:
                    if self.picamera:
                        self.release_camera()
                    for attempt in range(1, total_attempts + 1):
                        if wait_for_imx708_availability is not None and not cold_capture:
                            available = wait_for_imx708_availability(3.0)
                            if not available:
                                logger.warning(
                                    "IMX708 sigue ocupada tras release; intentando still igualmente (intento %s/%s).",
                                    attempt,
                                    total_attempts,
                                )
                        try:
                            capture_still_via_rpicam(
                                tmp_path,
                                size=(int(still_size[0]), int(still_size[1])),
                                jpeg_quality=jpeg_quality,
                            )
                            with open(tmp_path, "rb") as fh:
                                payload = fh.read()
                            self.last_jpeg = payload
                            return payload
                        except Exception as exc:
                            logger.error(
                                "Error capturando foto IMX708 (intento %s/%s): %s",
                                attempt,
                                total_attempts,
                                exc,
                            )
                            if attempt >= total_attempts:
                                if capture_still_via_picamera2 is not None:
                                    try:
                                        logger.warning(
                                            "Intentando fallback still IMX708 con Picamera2 tras fallo de rpicam-still."
                                        )
                                        capture_still_via_picamera2(
                                            tmp_path,
                                            config=self.imx708_specs,
                                            video_mode=self.imx708_mode or "standard",
                                        )
                                        with open(tmp_path, "rb") as fh:
                                            payload = fh.read()
                                        self.last_jpeg = payload
                                        return payload
                                    except Exception as fallback_exc:
                                        logger.error(
                                            "Fallback still IMX708 con Picamera2 también falló: %s",
                                            fallback_exc,
                                        )
                                return None
                            time.sleep(0.2)
                except Exception as exc:
                    logger.error(f"Error capturando foto IMX708: {exc}")
                    return None
                finally:
                    if resume_stream or was_camera_open:
                        try:
                            if not self.ensure_camera_open():
                                logger.warning("No se pudo reabrir IMX708 tras captura still.")
                            elif resume_stream:
                                self.start_streaming()
                        except Exception as exc:
                            logger.warning("No se pudo reabrir IMX708 tras captura still: %s", exc)
                    else:
                        self.release_camera()
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass

            if mode:
                self.set_mode(mode)

            if not self.ensure_camera_open():
                return None

            time.sleep(0.2)
            ret, frame = self.current_camera.read()
            if not ret or frame is None or frame.size == 0:
                return None

            frame = self._apply_zoom(frame)
            ok, jpeg = cv2.imencode(
                ".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, int(jpeg_quality)]
            )
            if not ok:
                return None
            return jpeg.tobytes()

    # ------------------------------------------------------------------
    # Info y limpieza
    # ------------------------------------------------------------------

    def get_camera_info(self) -> Dict[str, Any]:
        """Obtiene información básica de la cámara activa."""
        if self.camera_index == self.IMX708_ID:
            return {
                "camera_index": self.camera_index,
                "backend": "picamera",
                "resolution": [self.default_width, self.default_height],
                "fps": self.default_fps,
                "is_streaming": self.is_streaming,
                "is_open": self.picamera is not None,
                "zoom": self.zoom_factor,
                "specs": self.imx708_specs,
                "imx708_mode": self.imx708_mode,
            }

        if not self.current_camera or not self.current_camera.isOpened():
            return {"error": "No hay cámara activa"}
        try:
            width = int(self.current_camera.get(cv2.CAP_PROP_FRAME_WIDTH))
            height = int(self.current_camera.get(cv2.CAP_PROP_FRAME_HEIGHT))
            fps = int(self.current_camera.get(cv2.CAP_PROP_FPS))
            return {
                "camera_index": self.camera_index,
                "backend": "opencv",
                "resolution": [width, height],
                "fps": fps,
                "is_streaming": self.is_streaming,
                "zoom": self.zoom_factor,
            }
        except Exception as exc:
            logger.error(f"Error obteniendo info de cámara: {exc}")
            return {"error": str(exc)}

    def cleanup(self) -> None:
        """Limpieza total."""
        with self._camera_operation_lock:
            logger.info("Limpiando recursos de WebcamManager")
            self.stop_streaming()
            self.release_camera()
            try:
                cv2.destroyAllWindows()
            except Exception:
                pass
