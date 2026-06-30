"""Celery task that captures still images via the FastAPI service."""
from __future__ import annotations

import datetime as dt
import io
import json
import logging
import os
import re
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Any, Callable
from urllib.request import Request, urlopen

from celery import shared_task
from sqlalchemy import select

from adam.db.config import get_image_storage_dir
from adam.db.models import ImageCapture
from adam.db.repositories import ImageCaptureRepository
from adam.db.schemas import ImageCaptureCreate
from adam.distributed_lock import (
    acquire_distributed_lock,
    get_redis_client,
    refresh_distributed_lock,
    release_distributed_lock,
)
from adam.db.session import SessionLocal, ensure_db_initialized
from adam.image_metadata import compute_sha256, read_jpeg_dimensions
from adam.motor.calibration_runtime import (
    MotorCalibrationState,
    encoder_tolerance_deg,
    load_motor_calibration,
)
from adam.runtime_config import (
    get_runtime_float,
    get_runtime_int,
    get_runtime_updated_at,
)
from adam.safety import get_safety_trip_state, safety_trip_active
from adam.sensors.as5600 import AS5600_DEFAULT_ADDRESS, AS5600Encoder, EncoderReading
from adam.xbee.config import get_effective_xbee_config, xbee_capture_enabled

logger = logging.getLogger(__name__)
DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent.parent / "tmp"
DEFAULT_MOTOR_SPEED = 0.8
DEFAULT_FORWARD_DURATION = 10.0
DEFAULT_WAIT_AFTER_FORWARD = 4.0
DEFAULT_WAIT_BEFORE_BACKWARD = 4.0
DEFAULT_GUARD_POLL_SEC = 0.2
DEFAULT_GUARD_CHIP_NAME = "gpiochip0"
DEFAULT_GUARD_GPIO_A = 20  #final de carrera
DEFAULT_GUARD_GPIO_B = 21  #final de carrera
DEFAULT_BACKWARD_GUARD_GPIO_A = 7  #sensor ir
DEFAULT_BACKWARD_GUARD_GPIO_B = 6  #sensor ir
BACKWARD_GUARD_INACTIVE_VALUES = (0, 0)
DEFAULT_ENCODER_BUS = 1
DEFAULT_ENCODER_ADDRESS = AS5600_DEFAULT_ADDRESS
_CURL_HTTP_ERROR_RE = re.compile(r"returned error: (\d{3})")

_DEVICE_ID_CACHE: str | None = None
_FIRMWARE_VERSION_CACHE: str | None = None


def _resolve_device_id() -> str:
    """
    Return a stable identifier for the physical device.
    Prefers a stable MAC address (same value used by XBee "mac"), then falls back to
    legacy DEVICE_ID / hardware serial numbers, and finally a random UUID.
    """
    global _DEVICE_ID_CACHE
    if _DEVICE_ID_CACHE:
        return _DEVICE_ID_CACHE

    try:
        from adam.xbee.sender import detect_host_mac, normalize_mac

        configured_mac = (os.getenv("ARU_DEVICE_MAC") or os.getenv("ARU_MAC") or "").strip()
        if configured_mac and configured_mac.lower() != "auto":
            _DEVICE_ID_CACHE = normalize_mac(configured_mac) or configured_mac
            return _DEVICE_ID_CACHE

        host_mac = detect_host_mac()
        if host_mac:
            _DEVICE_ID_CACHE = normalize_mac(host_mac) or host_mac
            return _DEVICE_ID_CACHE
    except Exception:
        pass

    env_value = os.getenv("DEVICE_ID")
    if env_value:
        _DEVICE_ID_CACHE = env_value.strip()
        return _DEVICE_ID_CACHE

    serial_paths = (
        "/sys/firmware/devicetree/base/serial-number",  # Raspberry Pi, some ARM boards
        "/sys/class/dmi/id/product_serial",             # x86 platforms with DMI
    )
    for path in serial_paths:
        try:
            with open(path, "rb") as fh:
                raw = fh.read().replace(b"\x00", b"").decode().strip()
            if raw:
                _DEVICE_ID_CACHE = uuid.uuid5(uuid.NAMESPACE_DNS, raw).hex[:32]
                return _DEVICE_ID_CACHE
        except OSError:
            continue

    _DEVICE_ID_CACHE = uuid.uuid4().hex
    return _DEVICE_ID_CACHE


def _resolve_firmware_version() -> str:
    """
    Resolve the running firmware/software version string.
    Uses the FIRMWARE_VERSION env var, then the installed package version, then falls back to 'unknown'.
    """
    global _FIRMWARE_VERSION_CACHE
    if _FIRMWARE_VERSION_CACHE:
        return _FIRMWARE_VERSION_CACHE

    env_value = os.getenv("FIRMWARE_VERSION")
    if env_value:
        _FIRMWARE_VERSION_CACHE = env_value.strip()
        return _FIRMWARE_VERSION_CACHE

    try:
        _FIRMWARE_VERSION_CACHE = importlib_metadata.version("adam")
        return _FIRMWARE_VERSION_CACHE
    except importlib_metadata.PackageNotFoundError:
        pass

    _FIRMWARE_VERSION_CACHE = "unknown"
    return _FIRMWARE_VERSION_CACHE


def _get_setting(name: str, default: str) -> str:
    return os.getenv(name, default)


def _get_int_setting(name: str, default: int) -> int:
    raw_value = os.getenv(name)
    if raw_value is None or raw_value.strip() == "":
        return int(default)
    try:
        return int(raw_value, 10)
    except (TypeError, ValueError):
        logger.warning("Valor inválido para %s=%r. Usando %s", name, raw_value, default)
        return int(default)


def _get_float_setting(name: str, default: float) -> float:
    raw_value = _get_setting(name, str(default))
    try:
        return float(raw_value)
    except (TypeError, ValueError):
        logger.warning("Valor inválido para %s=%r. Usando %.2f", name, raw_value, default)
        return float(default)


def _get_dynamic_int_setting(name: str, default: int) -> int:
    runtime_value = get_runtime_int(name)
    if runtime_value is not None:
        return runtime_value
    return _get_int_setting(name, default)


def _get_dynamic_float_setting(name: str, default: float) -> float:
    runtime_value = get_runtime_float(name)
    if runtime_value is not None:
        return runtime_value
    return _get_float_setting(name, default)


def _health_timeout_setting() -> float:
    runtime_value = get_runtime_float("CAPTURE_HEALTH_TIMEOUT_SEC")
    if runtime_value is not None:
        return max(0.1, float(runtime_value))

    raw = os.getenv("CAPTURE_HEALTH_TIMEOUT_SEC")
    if raw is None or raw.strip() == "":
        raw = os.getenv("CAPTURE_HEALTH_TIMEOUT")
    if raw is None or raw.strip() == "":
        return 3.0
    try:
        parsed = float(raw)
    except (TypeError, ValueError):
        logger.warning(
            "Valor inválido para CAPTURE_HEALTH_TIMEOUT_SEC/CAPTURE_HEALTH_TIMEOUT=%r. Usando 3.00",
            raw,
        )
        return 3.0
    return max(0.1, float(parsed))


def _request_timeout_setting() -> float | None:
    runtime_value = get_runtime_float("CAPTURE_REQUEST_TIMEOUT_SEC")
    if runtime_value is None:
        raw = os.getenv("CAPTURE_REQUEST_TIMEOUT_SEC")
        if raw is None or raw.strip() == "":
            return None
        try:
            runtime_value = float(raw)
        except ValueError:
            return None
    return max(0.1, float(runtime_value))


def _request_timeout_retry_count_setting() -> int:
    runtime_value = get_runtime_int("CAPTURE_REQUEST_TIMEOUT_RETRIES")
    if runtime_value is None:
        runtime_value = get_runtime_int("CAPTURE_REQUEST_RETRIES")
    if runtime_value is not None:
        return max(0, int(runtime_value))

    raw = os.getenv("CAPTURE_REQUEST_TIMEOUT_RETRIES")
    if raw is None or raw.strip() == "":
        raw = os.getenv("CAPTURE_REQUEST_RETRIES")
    if raw is None or raw.strip() == "":
        return 1
    try:
        parsed = int(raw, 10)
    except (TypeError, ValueError):
        logger.warning(
            "Valor inválido para CAPTURE_REQUEST_TIMEOUT_RETRIES/CAPTURE_REQUEST_RETRIES=%r. Usando 1",
            raw,
        )
        return 1
    return max(0, parsed)


def _request_timeout_retry_delay_setting() -> float:
    runtime_value = get_runtime_float("CAPTURE_REQUEST_TIMEOUT_RETRY_DELAY_SEC")
    if runtime_value is None:
        runtime_value = get_runtime_float("CAPTURE_REQUEST_RETRY_DELAY_SEC")
    if runtime_value is not None:
        return max(0.0, float(runtime_value))

    raw = os.getenv("CAPTURE_REQUEST_TIMEOUT_RETRY_DELAY_SEC")
    if raw is None or raw.strip() == "":
        raw = os.getenv("CAPTURE_REQUEST_RETRY_DELAY_SEC")
    if raw is None or raw.strip() == "":
        return 1.0
    try:
        parsed = float(raw)
    except (TypeError, ValueError):
        logger.warning(
            "Valor inválido para CAPTURE_REQUEST_TIMEOUT_RETRY_DELAY_SEC/CAPTURE_REQUEST_RETRY_DELAY_SEC=%r. Usando 1.00",
            raw,
        )
        return 1.0
    return max(0.0, float(parsed))


def _capture_validation_default_min_bytes(*, file_format: str) -> int:
    return 20_000 if (file_format or "").strip().lower() == "avif" else 0


def _capture_validation_default_max_bytes(*, file_format: str) -> int:
    return 200_000 if (file_format or "").strip().lower() == "avif" else 0


def _capture_validation_min_bytes_setting(*, file_format: str) -> int:
    runtime_value = get_runtime_int("CAPTURE_VALIDATION_MIN_BYTES")
    if runtime_value is not None:
        return max(0, int(runtime_value))
    return max(0, _get_int_setting("CAPTURE_VALIDATION_MIN_BYTES", _capture_validation_default_min_bytes(file_format=file_format)))


def _capture_validation_max_bytes_setting(*, file_format: str) -> int:
    runtime_value = get_runtime_int("CAPTURE_VALIDATION_MAX_BYTES")
    if runtime_value is not None:
        return max(0, int(runtime_value))
    return max(0, _get_int_setting("CAPTURE_VALIDATION_MAX_BYTES", _capture_validation_default_max_bytes(file_format=file_format)))


def _capture_validation_retry_count_setting() -> int:
    runtime_value = get_runtime_int("CAPTURE_VALIDATION_RETRIES")
    if runtime_value is not None:
        return max(0, int(runtime_value))
    return max(0, _get_int_setting("CAPTURE_VALIDATION_RETRIES", 2))


def _capture_validation_retry_delay_setting() -> float:
    runtime_value = get_runtime_float("CAPTURE_VALIDATION_RETRY_DELAY_SEC")
    if runtime_value is not None:
        return max(0.0, float(runtime_value))
    return max(0.0, _get_float_setting("CAPTURE_VALIDATION_RETRY_DELAY_SEC", 0.5))


def _sleep(seconds: float) -> None:
    if seconds > 0:
        time.sleep(seconds)


def _abort_for_safety_trip(host: str, *, stage: str) -> str | None:
    state = get_safety_trip_state()
    if not state.active:
        return None

    try:
        trigger_motor_stop(host)
    except Exception as exc:
        logger.warning("No se pudo forzar motor/stop durante safety trip en %s: %s", stage, exc)

    logger.warning(
        "Safety trip activo en %s. reason=%s source=%s tripped_at=%s",
        stage,
        state.reason,
        state.source,
        state.tripped_at,
    )
    return f"skipped: safety trip ({stage})"


def _sleep_with_safety_trip(host: str, seconds: float, *, stage: str, poll_sec: float = 0.2) -> bool:
    if seconds <= 0:
        return True

    poll_interval = max(0.05, float(poll_sec))
    started_at = time.monotonic()
    while True:
        if safety_trip_active():
            _abort_for_safety_trip(host, stage=stage)
            return False
        elapsed = time.monotonic() - started_at
        remaining = seconds - elapsed
        if remaining <= 0:
            return True
        _sleep(min(poll_interval, remaining))


def _motor_guard_poll_setting() -> float:
    poll = _get_dynamic_float_setting("CAPTURE_MOTOR_GUARD_POLL_SEC", DEFAULT_GUARD_POLL_SEC)
    return max(0.05, float(poll))


def _backward_guard_poll_setting() -> float:
    runtime_value = get_runtime_float("CAPTURE_MOTOR_BACKWARD_GUARD_POLL_SEC")
    if runtime_value is not None:
        return max(0.05, float(runtime_value))

    raw_value = os.getenv("CAPTURE_MOTOR_BACKWARD_GUARD_POLL_SEC")
    if raw_value is None or raw_value.strip() == "":
        return _motor_guard_poll_setting()
    try:
        return max(0.05, float(raw_value))
    except (TypeError, ValueError):
        logger.warning(
            "Valor inválido para CAPTURE_MOTOR_BACKWARD_GUARD_POLL_SEC=%r. Usando %.2f",
            raw_value,
            _motor_guard_poll_setting(),
        )
        return _motor_guard_poll_setting()


def _gpio_setting(name: str, default: int) -> int:
    raw_value = os.getenv(name)
    if raw_value is None or raw_value.strip() == "":
        return int(default)
    try:
        return int(raw_value, 10)
    except (TypeError, ValueError):
        logger.warning("Valor inválido para %s=%r. Usando %s", name, raw_value, default)
        return int(default)


def _guard_chip_setting() -> str:
    raw_value = os.getenv("CAPTURE_MOTOR_GUARD_CHIP_NAME", DEFAULT_GUARD_CHIP_NAME).strip()
    return raw_value or DEFAULT_GUARD_CHIP_NAME


def _backward_guard_chip_setting() -> str:
    raw_value = os.getenv("CAPTURE_MOTOR_BACKWARD_GUARD_CHIP_NAME")
    if raw_value is None or raw_value.strip() == "":
        return _guard_chip_setting()
    raw_value = raw_value.strip()
    return raw_value or _guard_chip_setting()


class _GuardGPIOReader:
    def __init__(
        self,
        *,
        gpio_a: int,
        gpio_b: int,
        chip_name: str,
        bias: str = "pull_down",
        consumer: str = "motor_guard",
    ) -> None:
        try:
            import gpiod
        except Exception as exc:  # pragma: no cover - hardware dependency
            raise RuntimeError(f"gpiod no disponible: {exc}") from exc

        self._gpio_a = int(gpio_a)
        self._gpio_b = int(gpio_b)
        self._chip = gpiod.Chip(chip_name)
        self._line_a = self._chip.get_line(self._gpio_a)
        self._line_b = self._chip.get_line(self._gpio_b)
        request_flags = 0
        if bias == "pull_down":
            request_flags = getattr(gpiod, "LINE_REQ_FLAG_BIAS_PULL_DOWN", 0)
        elif bias == "pull_up":
            request_flags = getattr(gpiod, "LINE_REQ_FLAG_BIAS_PULL_UP", 0)
        self._line_a.request(
            consumer=consumer,
            type=gpiod.LINE_REQ_DIR_IN,
            flags=request_flags,
        )
        self._line_b.request(
            consumer=consumer,
            type=gpiod.LINE_REQ_DIR_IN,
            flags=request_flags,
        )

    @property
    def gpio_a(self) -> int:
        return self._gpio_a

    @property
    def gpio_b(self) -> int:
        return self._gpio_b

    def read_values(self) -> tuple[int, int]:
        return int(self._line_a.get_value()), int(self._line_b.get_value())

    def close(self) -> None:
        if self._line_a is not None:
            try:
                self._line_a.release()
            except Exception:
                pass
        if self._line_b is not None:
            try:
                self._line_b.release()
            except Exception:
                pass
        if self._chip is not None:
            try:
                self._chip.close()
            except Exception:
                pass
        self._line_a = None
        self._line_b = None
        self._chip = None

    def __enter__(self) -> "_GuardGPIOReader":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def _try_open_guard_reader() -> _GuardGPIOReader | None:
    return _try_open_named_guard_reader(
        gpio_a_env="CAPTURE_MOTOR_GUARD_GPIO_A",
        gpio_b_env="CAPTURE_MOTOR_GUARD_GPIO_B",
        default_gpio_a=DEFAULT_GUARD_GPIO_A,
        default_gpio_b=DEFAULT_GUARD_GPIO_B,
        chip_name=_guard_chip_setting(),
        bias="pull_down",
        consumer="motor_guard_forward",
        label="GPIO guard de avance",
    )


def _try_open_backward_guard_reader() -> _GuardGPIOReader | None:
    return _try_open_named_guard_reader(
        gpio_a_env="CAPTURE_MOTOR_BACKWARD_GUARD_GPIO_A",
        gpio_b_env="CAPTURE_MOTOR_BACKWARD_GUARD_GPIO_B",
        default_gpio_a=DEFAULT_BACKWARD_GUARD_GPIO_A,
        default_gpio_b=DEFAULT_BACKWARD_GUARD_GPIO_B,
        chip_name=_backward_guard_chip_setting(),
        bias="pull_down",
        consumer="motor_guard_backward",
        label="GPIO guard de retroceso",
    )


def _try_open_named_guard_reader(
    *,
    gpio_a_env: str,
    gpio_b_env: str,
    default_gpio_a: int,
    default_gpio_b: int,
    chip_name: str,
    bias: str,
    consumer: str,
    label: str,
) -> _GuardGPIOReader | None:
    gpio_a = _gpio_setting(gpio_a_env, default_gpio_a)
    gpio_b = _gpio_setting(gpio_b_env, default_gpio_b)
    if gpio_a == gpio_b:
        logger.warning("%s no inicializado: GPIO A y B son iguales (%s).", label, gpio_a)
        return None
    try:
        return _GuardGPIOReader(
            gpio_a=gpio_a,
            gpio_b=gpio_b,
            chip_name=chip_name,
            bias=bias,
            consumer=consumer,
        )
    except Exception as exc:  # pragma: no cover - hardware dependency
        logger.warning(
            "No se pudo inicializar %s (chip=%s gpio_a=%s gpio_b=%s): %s",
            label,
            chip_name,
            gpio_a,
            gpio_b,
            exc,
        )
        return None


def _parse_i2c_address(value: str, default: int) -> int:
    raw = (value or "").strip()
    if not raw:
        return int(default)
    try:
        return int(raw, 0)
    except ValueError:
        logger.warning("Valor inválido para dirección I2C %r. Usando 0x%02X", value, default)
        return int(default)


def _encoder_bus_setting() -> int:
    raw_value = os.getenv("CAPTURE_MOTOR_ENCODER_BUS")
    if raw_value is None or raw_value.strip() == "":
        return DEFAULT_ENCODER_BUS
    try:
        parsed = int(raw_value, 10)
    except (TypeError, ValueError):
        logger.warning("Valor inválido para CAPTURE_MOTOR_ENCODER_BUS=%r. Usando %s", raw_value, DEFAULT_ENCODER_BUS)
        return DEFAULT_ENCODER_BUS
    return max(0, parsed)


def _encoder_address_setting() -> int:
    return _parse_i2c_address(os.getenv("CAPTURE_MOTOR_ENCODER_ADDRESS", ""), DEFAULT_ENCODER_ADDRESS)


def _try_open_encoder() -> AS5600Encoder | None:
    bus_number = _encoder_bus_setting()
    address = _encoder_address_setting()
    try:
        return AS5600Encoder(bus_number=bus_number, address=address)
    except Exception as exc:  # pragma: no cover - hardware dependency
        logger.warning(
            "No se pudo inicializar encoder AS5600 (bus=%s address=0x%02X): %s",
            bus_number,
            address,
            exc,
        )
        return None


def _read_guard_feedback(
    guard: _GuardGPIOReader | None,
    *,
    inactive_values: tuple[int, int],
    error_prefix: str,
) -> tuple[int, int] | None:
    if guard is None:
        return None
    try:
        return guard.read_values()
    except Exception as exc:  # pragma: no cover - hardware dependency
        logger.warning("%s: %s", error_prefix, exc)
        return inactive_values


def _read_encoder_feedback(
    encoder: AS5600Encoder | None,
    *,
    error_prefix: str,
) -> EncoderReading | None:
    if encoder is None:
        return None
    try:
        return encoder.read()
    except Exception as exc:  # pragma: no cover - hardware dependency
        logger.warning("%s: %s", error_prefix, exc)
        return None


def _format_encoder_progress(reading: EncoderReading | None) -> str | None:
    if reading is None:
        return None
    return (
        "Encoder: angulo=%7.2f deg | vueltas=%5d | angulo total=%9.2f deg"
        % (reading.angle_deg, reading.turn_count, reading.total_angle)
    )


def _motion_status_message(
    guard_label: str,
    *,
    guard: _GuardGPIOReader | None,
    guard_values: tuple[int, int] | None,
    encoder_reading: EncoderReading | None,
    initial: bool = False,
) -> str | None:
    parts: list[str] = []
    if guard is not None and guard_values is not None:
        gpio_a, gpio_b = guard_values
        parts.append(f"GPIO {guard.gpio_a}={gpio_a}, GPIO {guard.gpio_b}={gpio_b}")
    encoder_text = _format_encoder_progress(encoder_reading)
    if encoder_text:
        parts.append(encoder_text)
    if not parts:
        return None
    suffix = " inicial" if initial else ""
    return f"{guard_label}{suffix} | " + " | ".join(parts)


@dataclass(frozen=True)
class MotorMotionResult:
    stop_reason: str
    actual_duration: float
    guard_values: tuple[int, int] | None
    encoder_reading: EncoderReading | None
    encoder_fallback_used: bool

    @property
    def stopped_by_guard(self) -> bool:
        return self.stop_reason == "guard"

    @property
    def stopped_by_target(self) -> bool:
        return self.stop_reason == "target"


@dataclass(frozen=True)
class CaptureSizeValidationResult:
    valid: bool
    size_bytes: int
    min_bytes: int
    max_bytes: int
    reason: str | None = None


def _target_reached(reading: EncoderReading | None, *, target_total_deg: float, tolerance_deg: float) -> bool:
    if reading is None:
        return False
    target_total_deg = max(0.0, float(target_total_deg))
    tolerance_deg = max(0.0, float(tolerance_deg))
    return abs(reading.total_angle) + tolerance_deg >= target_total_deg


def _stop_motor_safely(host: str, *, direction: str, reason: str) -> None:
    try:
        trigger_motor_stop(host)
    except Exception as exc:
        logger.warning("No se pudo detener motor %s (%s): %s", direction, reason, exc)


def _unlink_capture_file(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _path_size_bytes(path: Path) -> int | None:
    try:
        return int(path.stat().st_size)
    except OSError:
        return None


def _validate_capture_size(
    path: Path,
    *,
    min_bytes: int,
    max_bytes: int,
) -> CaptureSizeValidationResult:
    try:
        size_bytes = int(path.stat().st_size)
    except OSError as exc:
        raise RuntimeError(f"No se pudo leer el tamaño de la captura {path}") from exc

    min_limit = max(0, int(min_bytes))
    max_limit = max(0, int(max_bytes))
    if min_limit > 0 and size_bytes < min_limit:
        return CaptureSizeValidationResult(
            valid=False,
            size_bytes=size_bytes,
            min_bytes=min_limit,
            max_bytes=max_limit,
            reason="below_min",
        )
    if max_limit > 0 and size_bytes > max_limit:
        return CaptureSizeValidationResult(
            valid=False,
            size_bytes=size_bytes,
            min_bytes=min_limit,
            max_bytes=max_limit,
            reason="above_max",
        )
    return CaptureSizeValidationResult(
        valid=True,
        size_bytes=size_bytes,
        min_bytes=min_limit,
        max_bytes=max_limit,
        reason=None,
    )


def _run_motor_with_monitoring(
    host: str,
    *,
    direction: str,
    motor_speed: float,
    duration: float,
    guard: _GuardGPIOReader | None,
    poll_interval: float,
    inactive_values: tuple[int, int],
    stop_condition: Callable[[int, int], bool],
    guard_label: str,
    encoder_target_deg: float | None = None,
    encoder_tolerance: float = 0.0,
) -> MotorMotionResult:
    if duration <= 0.0:
        return MotorMotionResult(
            stop_reason="timeout",
            actual_duration=0.0,
            guard_values=None,
            encoder_reading=None,
            encoder_fallback_used=False,
        )

    guard_values = _read_guard_feedback(
        guard,
        inactive_values=inactive_values,
        error_prefix=f"Error leyendo {guard_label}",
    )
    if guard_values is not None:
        gpio_a, gpio_b = guard_values
        if stop_condition(gpio_a, gpio_b):
            if guard is not None:
                guard.close()
            return MotorMotionResult(
                stop_reason="guard",
                actual_duration=0.0,
                guard_values=guard_values,
                encoder_reading=None,
                encoder_fallback_used=False,
            )

    encoder = _try_open_encoder() if encoder_target_deg is not None else None
    encoder_fallback_used = encoder_target_deg is not None and encoder is None
    encoder_reading: EncoderReading | None = None
    if encoder is not None:
        encoder_reading = _read_encoder_feedback(
            encoder,
            error_prefix="Error leyendo encoder AS5600 inicial",
        )
        if encoder_reading is None:
            encoder.close()
            encoder = None
            encoder_fallback_used = True

    initial_status_message = _motion_status_message(
        guard_label,
        guard=guard,
        guard_values=guard_values,
        encoder_reading=encoder_reading,
        initial=True,
    )
    if initial_status_message:
        logger.info(initial_status_message)

    try:
        trigger_motor(host, direction, motor_speed, duration)
        start = time.monotonic()
        next_guard_poll = start
        next_encoder_poll = start
        stop_reason = "timeout"

        while True:
            if safety_trip_active():
                _abort_for_safety_trip(host, stage=f"{direction}_running")
                stop_reason = "safety"
                break

            now = time.monotonic()
            elapsed = now - start
            if elapsed >= duration:
                break

            guard_polled = False
            if guard is not None and now >= next_guard_poll:
                guard_values = _read_guard_feedback(
                    guard,
                    inactive_values=inactive_values,
                    error_prefix=f"Error leyendo {guard_label}",
                )
                gpio_a, gpio_b = guard_values
                guard_polled = True
                if stop_condition(gpio_a, gpio_b):
                    status_message = _motion_status_message(
                        guard_label,
                        guard=guard,
                        guard_values=guard_values,
                        encoder_reading=encoder_reading,
                    )
                    if status_message:
                        logger.info(status_message)
                    stop_reason = "guard"
                    break
                next_guard_poll = now + poll_interval

            encoder_polled = False
            if encoder is not None and now >= next_encoder_poll:
                latest_reading = _read_encoder_feedback(
                    encoder,
                    error_prefix="Error leyendo encoder AS5600",
                )
                if latest_reading is None:
                    logger.warning(
                        "Encoder no disponible durante movimiento %s; se continúa con fallback por tiempo.",
                        direction,
                    )
                    encoder.close()
                    encoder = None
                    encoder_fallback_used = True
                else:
                    encoder_reading = latest_reading
                    encoder_polled = True
                    if encoder_target_deg is not None and _target_reached(
                        encoder_reading,
                        target_total_deg=encoder_target_deg,
                        tolerance_deg=encoder_tolerance,
                    ):
                        status_message = _motion_status_message(
                            guard_label,
                            guard=guard,
                            guard_values=guard_values,
                            encoder_reading=encoder_reading,
                        )
                        if status_message:
                            logger.info(status_message)
                        stop_reason = "target"
                        break
                    next_encoder_poll = now + poll_interval

            if guard_polled or encoder_polled:
                status_message = _motion_status_message(
                    guard_label,
                    guard=guard,
                    guard_values=guard_values,
                    encoder_reading=encoder_reading,
                )
                if status_message:
                    logger.info(status_message)

            now = time.monotonic()
            elapsed = now - start
            remaining = duration - elapsed
            if remaining <= 0:
                break

            sleep_for = remaining
            if guard is not None:
                sleep_for = min(sleep_for, max(0.0, next_guard_poll - now))
            if encoder is not None:
                sleep_for = min(sleep_for, max(0.0, next_encoder_poll - now))
            time.sleep(max(0.01, sleep_for))

        actual_duration = min(duration, max(0.0, time.monotonic() - start))
        _stop_motor_safely(host, direction=direction, reason=stop_reason)
        return MotorMotionResult(
            stop_reason=stop_reason,
            actual_duration=actual_duration,
            guard_values=guard_values,
            encoder_reading=encoder_reading,
            encoder_fallback_used=encoder_fallback_used,
        )
    finally:
        if encoder is not None:
            encoder.close()
        if guard is not None:
            guard.close()


IMAGE_STORAGE_DIR = get_image_storage_dir().resolve()


def build_url(host: str, quality: int) -> str:
    safe_host = host.rstrip("/")
    return f"{safe_host}/api/camera/still?quality={quality}"


def build_motor_url(host: str, direction: str) -> str:
    safe_host = host.rstrip("/")
    return f"{safe_host}/api/motor/{direction}"


def build_health_url(host: str, *, probe: bool = False) -> str:
    safe_host = host.rstrip("/")
    if probe:
        return f"{safe_host}/api/health?probe=1"
    return f"{safe_host}/api/health"


def _fetch_camera_health(
    host: str, *, probe: bool = False, timeout: float | None = None
) -> dict[str, Any] | None:
    if timeout is None:
        timeout = _health_timeout_setting()
    url = build_health_url(host, probe=probe)
    try:
        request = Request(url, headers={"Accept": "application/json"})
        with urlopen(request, timeout=timeout) as response:
            payload = response.read()
    except Exception as exc:
        logger.warning("No se pudo consultar /api/health (%s): %s", url, exc)
        return None
    try:
        data = json.loads(payload)
    except Exception as exc:
        logger.warning("Respuesta inválida desde /api/health (%s): %s", url, exc)
        return None
    if not isinstance(data, dict):
        logger.warning("Respuesta inesperada desde /api/health (%s): %r", url, data)
        return None
    return data


def _capture_health_probe_enabled() -> bool:
    raw = os.getenv("HEALTH_PROBE_CAPTURE")
    if raw is None or raw.strip() == "":
        raw = os.getenv("CAPTURE_HEALTH_PROBE_ENABLED", "1")
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _camera_available(host: str) -> bool:
    probe_enabled = _capture_health_probe_enabled()
    health = _fetch_camera_health(host, probe=probe_enabled)
    if not health:
        return False
    camera_ready = health.get("camera_ready")
    if camera_ready is False:
        return False
    try:
        detected = int(health.get("cameras_detected", 0))
    except (TypeError, ValueError):
        detected = 0
    if not probe_enabled:
        return detected > 0
    active_camera = health.get("active_camera")
    return detected > 0 and active_camera is not None


def _capture_still_preflight_enabled() -> bool:
    raw = os.getenv("CAPTURE_STILL_PREFLIGHT_ENABLED", "1").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _camera_still_preflight_ok(url: str) -> bool:
    if not _capture_still_preflight_enabled():
        return True

    logger.info("Verificando still image antes de mover motor via %s", url)
    try:
        with tempfile.TemporaryDirectory(prefix="adam_still_probe_") as tmp_dir:
            probe_path, _ = capture_photo(Path(tmp_dir), url)
            try:
                probe_path.unlink()
            except OSError:
                pass
        return True
    except Exception as exc:
        logger.warning("Still preflight falló (%s): %s", url, exc)
        return False


def _camera_alarm_enabled() -> bool:
    raw = os.getenv("ALARM_CAMERA_UNAVAILABLE_ENABLED", "1").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _camera_alarm_description() -> str:
    raw = os.getenv("ALARM_CAMERA_UNAVAILABLE_DESCRIPTION", "Camera unavailable").strip()
    return raw or "Camera unavailable"


def _enqueue_camera_alarm(host: str, task_id: str | None) -> None:
    if not _camera_alarm_enabled():
        return
    metadata = {"reason": "camera_unavailable", "host": host, "capture_task_id": task_id}
    try:
        from adam.tasks.alarms import raise_alarm

        raise_alarm.delay(
            _camera_alarm_description(),
            alarm_at=dt.datetime.now(dt.timezone.utc),
            metadata=metadata,
            project="adam",
        )
        logger.info("Alarma encolada: camara no disponible.")
    except Exception:
        logger.exception("No se pudo encolar alarma por camara no disponible.")


def trigger_motor(host: str, direction: str, speed: float, duration: float) -> None:
    payload = json.dumps({"speed": speed, "duration": duration})
    motor_url = build_motor_url(host, direction)
    cmd = ["curl", "-fsSL"]
    request_timeout = _request_timeout_setting()
    if request_timeout is not None:
        cmd.extend(["--max-time", str(request_timeout)])
    cmd.extend(
        [
            "-X",
            "POST",
            "-H",
            "Content-Type: application/json",
            "-d",
            payload,
            motor_url,
        ]
    )
    try:
        subprocess.run(cmd, check=True)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"curl falló controlando el motor ({direction}, código {exc.returncode})"
        ) from exc


def trigger_motor_stop(host: str) -> None:
    motor_url = build_motor_url(host, "stop")
    cmd = ["curl", "-fsSL"]
    request_timeout = _request_timeout_setting()
    if request_timeout is not None:
        cmd.extend(["--max-time", str(request_timeout)])
    cmd.extend(["-X", "POST", motor_url])
    try:
        subprocess.run(cmd, check=True)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"curl falló deteniendo el motor (código {exc.returncode})"
        ) from exc


def _run_motor_with_gpio_guard(
    host: str,
    *,
    direction: str,
    motor_speed: float,
    duration: float,
    guard: _GuardGPIOReader | None,
    poll_interval: float,
    inactive_values: tuple[int, int],
    stop_condition: Callable[[int, int], bool],
    guard_label: str,
    wait_without_guard: bool,
) -> MotorMotionResult:
    result = _run_motor_with_monitoring(
        host,
        direction=direction,
        motor_speed=motor_speed,
        duration=duration,
        guard=guard,
        poll_interval=poll_interval,
        inactive_values=inactive_values,
        stop_condition=stop_condition,
        guard_label=guard_label,
        encoder_target_deg=None,
    )
    if guard is None and not wait_without_guard and result.stop_reason == "timeout":
        logger.info("Movimiento %s completado por timeout sin GPIO guard.", direction)
    return result


def _run_forward_with_gpio_guard(
    host: str, motor_speed: float, forward_duration: float
) -> MotorMotionResult:
    return _run_motor_with_gpio_guard(
        host,
        direction="forward",
        motor_speed=motor_speed,
        duration=forward_duration,
        guard=_try_open_guard_reader(),
        poll_interval=_motor_guard_poll_setting(),
        inactive_values=(0, 0),
        stop_condition=lambda gpio_a, gpio_b: bool(gpio_a or gpio_b),
        guard_label="GPIO guard de avance",
        wait_without_guard=True,
    )


def _run_backward_with_gpio_guard(
    host: str, motor_speed: float, backward_duration: float
) -> MotorMotionResult:
    return _run_motor_with_gpio_guard(
        host,
        direction="backward",
        motor_speed=motor_speed,
        duration=backward_duration,
        guard=_try_open_backward_guard_reader(),
        poll_interval=_backward_guard_poll_setting(),
        inactive_values=BACKWARD_GUARD_INACTIVE_VALUES,
        stop_condition=lambda gpio_a, gpio_b: bool(gpio_a or gpio_b),
        guard_label="GPIO guard de retroceso",
        wait_without_guard=False,
    )


def _run_forward_with_calibration(
    host: str,
    motor_speed: float,
    forward_duration: float,
    calibration: MotorCalibrationState,
) -> MotorMotionResult:
    return _run_motor_with_monitoring(
        host,
        direction="forward",
        motor_speed=motor_speed,
        duration=forward_duration,
        guard=_try_open_guard_reader(),
        poll_interval=_motor_guard_poll_setting(),
        inactive_values=(0, 0),
        stop_condition=lambda gpio_a, gpio_b: bool(gpio_a or gpio_b),
        guard_label="GPIO guard de avance",
        encoder_target_deg=calibration.park_target_deg,
        encoder_tolerance=encoder_tolerance_deg(),
    )


def _run_backward_with_calibration(
    host: str,
    motor_speed: float,
    backward_duration: float,
    calibration: MotorCalibrationState,
) -> MotorMotionResult:
    return _run_motor_with_monitoring(
        host,
        direction="backward",
        motor_speed=motor_speed,
        duration=backward_duration,
        guard=_try_open_backward_guard_reader(),
        poll_interval=_backward_guard_poll_setting(),
        inactive_values=BACKWARD_GUARD_INACTIVE_VALUES,
        stop_condition=lambda gpio_a, gpio_b: bool(gpio_a or gpio_b),
        guard_label="GPIO guard de retroceso",
        encoder_target_deg=calibration.park_target_deg,
        encoder_tolerance=encoder_tolerance_deg(),
    )


def _run_backward_motion(
    host: str,
    *,
    motor_speed: float,
    backward_duration: float,
    use_calibration: bool,
    calibration: MotorCalibrationState | None,
) -> MotorMotionResult | None:
    if backward_duration <= 0:
        return None

    if use_calibration and calibration is not None:
        logger.info(
            "Activando motor atrás con calibración (objetivo %.2f deg, timeout %.2fs, velocidad %.2f)",
            calibration.park_target_deg,
            backward_duration,
            motor_speed,
        )
        backward_result = _run_backward_with_calibration(host, motor_speed, backward_duration, calibration)
        if backward_result.stopped_by_target:
            logger.info(
                "Motor atrás detenido por objetivo encoder tras %.2fs.",
                backward_result.actual_duration,
            )
        elif backward_result.stopped_by_guard:
            logger.info(
                "Motor atrás detenido por GPIO guard tras %.2fs.",
                backward_result.actual_duration,
            )
        elif backward_result.stop_reason == "timeout":
            logger.warning(
                "Motor atrás agotó timeout de %.2fs sin llegar a park.",
                backward_duration,
            )
        encoder_progress = _format_encoder_progress(backward_result.encoder_reading)
        if encoder_progress:
            logger.info("Encoder final de retroceso | %s", encoder_progress)
        return backward_result

    logger.info(
        "Activando motor atrás durante %.2fs (velocidad %.2f)",
        backward_duration,
        motor_speed,
    )
    backward_result = _run_backward_with_gpio_guard(host, motor_speed, backward_duration)
    if backward_result.stopped_by_guard:
        logger.info(
            "Motor detenido por GPIO guard de retroceso tras %.2fs.",
            backward_result.actual_duration,
        )
    return backward_result


def capture_photo(output_dir: Path, url: str) -> tuple[Path, dt.datetime]:
    request_timeout = _request_timeout_setting()
    timeout_retries = _request_timeout_retry_count_setting()
    retry_delay = _request_timeout_retry_delay_setting()
    total_attempts = max(1, timeout_retries + 1)

    for attempt in range(1, total_attempts + 1):
        started_monotonic = time.monotonic()
        captured_at = dt.datetime.now(dt.timezone.utc)
        timestamp = captured_at.astimezone().strftime("%Y%m%d_%H%M%S")
        filename = output_dir / f"foto_{timestamp}.jpg"
        cmd = ["curl", "-fsSL"]
        if request_timeout is not None:
            cmd.extend(["--max-time", str(request_timeout)])
        cmd.extend(["-o", str(filename), url])
        try:
            subprocess.run(cmd, check=True, capture_output=True, text=True)
            elapsed_ms = int((time.monotonic() - started_monotonic) * 1000)
            logger.info(
                "Captura still OK (intento %s/%s, size_bytes=%s, elapsed_ms=%s): %s",
                attempt,
                total_attempts,
                _path_size_bytes(filename),
                elapsed_ms,
                filename,
            )
            return filename, captured_at
        except subprocess.CalledProcessError as exc:
            if filename.exists():
                try:
                    filename.unlink()
                except OSError:
                    pass

            stderr = (exc.stderr or "").strip()
            if stderr:
                logger.warning(
                    "Captura still falló (intento %s/%s, código %s): %s",
                    attempt,
                    total_attempts,
                    exc.returncode,
                    stderr,
                )
            else:
                logger.warning(
                    "Captura still falló (intento %s/%s, código %s).",
                    attempt,
                    total_attempts,
                    exc.returncode,
                )

            retry_reason: str | None = None
            if exc.returncode == 28:
                retry_reason = "timeout"
            elif exc.returncode == 22:
                match = _CURL_HTTP_ERROR_RE.search(stderr)
                status_code = int(match.group(1)) if match else None
                if status_code is not None and 500 <= status_code <= 599:
                    retry_reason = f"HTTP {status_code}"

            if retry_reason and attempt < total_attempts:
                logger.info(
                    "Captura still falló por %s. Reintentando en %.2fs (%s/%s).",
                    retry_reason,
                    retry_delay,
                    attempt + 1,
                    total_attempts,
                )
                _sleep(retry_delay)
                continue

            message = f"curl falló (código {exc.returncode})"
            if stderr:
                message = f"{message}: {stderr}"
            raise RuntimeError(message) from exc

    raise RuntimeError("curl falló: agotados los reintentos")


def _normalize_image_format(value: str | None) -> str:
    raw = (value or "").strip().lower()
    if raw in {"avif"}:
        return "avif"
    if raw in {"jpeg", "jpg"}:
        return "jpeg"
    return "jpeg"


def _capture_store_format() -> str:
    configured = (
        os.getenv("CAPTURE_IMAGE_FORMAT")
        or os.getenv("CAPTURE_STORE_FORMAT")
        or os.getenv("ARU_CAPTURE_IMAGE_FORMAT")
        or os.getenv("ARU_XBEE_IMAGE_FORMAT")
        or "jpeg"
    )
    return _normalize_image_format(configured)


def _avif_speed_setting() -> int:
    default_speed = _get_int_setting("ARU_XBEE_AVIF_SPEED", 6)
    return max(0, min(10, _get_int_setting("CAPTURE_AVIF_SPEED", default_speed)))


def _avif_quality_setting(*, capture_quality: int) -> int:
    fallback = _get_int_setting("ARU_XBEE_FULL_QUALITY", capture_quality)
    return max(0, min(100, _get_int_setting("CAPTURE_AVIF_QUALITY", fallback)))


def _convert_to_avif(*, source_path: Path, quality: int, avif_speed: int) -> Path:
    started_monotonic = time.monotonic()
    source_size_bytes = _path_size_bytes(source_path)
    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("Para guardar AVIF instala 'pillow' y 'pillow-avif-plugin'.") from exc

    try:
        import pillow_avif  # noqa: F401
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("Para guardar AVIF instala 'pillow-avif-plugin'.") from exc

    dest_path = source_path.with_suffix(".avif")
    quality_int = max(0, min(100, int(quality)))
    speed_int = max(0, min(10, int(avif_speed)))
    with Image.open(source_path) as image:
        image = image.convert("RGB")
        buffer = io.BytesIO()
        try:
            image.save(buffer, format="AVIF", quality=quality_int, speed=speed_int)
        except TypeError:
            image.save(buffer, format="AVIF", quality=quality_int)
    dest_bytes = buffer.getvalue()
    dest_path.write_bytes(dest_bytes)
    logger.info(
        "Conversión AVIF completada: %s -> %s (src_bytes=%s dest_bytes=%s quality=%s speed=%s elapsed_ms=%s)",
        source_path,
        dest_path,
        source_size_bytes,
        len(dest_bytes),
        quality_int,
        speed_int,
        int((time.monotonic() - started_monotonic) * 1000),
    )
    return dest_path


def _read_image_dimensions(file_path: Path) -> tuple[int, int] | None:
    suffix = file_path.suffix.lower()
    if suffix in {".jpg", ".jpeg"}:
        try:
            return read_jpeg_dimensions(file_path)
        except OSError:
            return None

    try:
        from PIL import Image
    except ImportError:  # pragma: no cover
        return None
    if suffix == ".avif":
        try:
            import pillow_avif  # noqa: F401
        except ImportError:  # pragma: no cover
            return None

    try:
        with Image.open(file_path) as image:
            width, height = image.size
    except Exception:
        return None

    if width <= 0 or height <= 0:
        return None
    return int(width), int(height)


def _format_from_path(photo_path: Path) -> str:
    suffix = photo_path.suffix.lower().lstrip(".")
    return _normalize_image_format(suffix)


def _relative_photo_path(photo_path: Path) -> Path:
    absolute_path = photo_path.resolve()
    try:
        return absolute_path.relative_to(IMAGE_STORAGE_DIR)
    except ValueError:
        return Path(photo_path.name)


def _persist_capture_metadata(
    photo_path: Path,
    captured_at: dt.datetime,
    task_id: str | None,
    quality: int,
    extra_metadata: dict[str, Any],
) -> ImageCapture | None:
    ensure_db_initialized()
    hash_sha256: str | None = None
    media_attributes: dict[str, Any] | None = None
    try:
        hash_sha256 = compute_sha256(photo_path)
    except OSError:
        logger.warning("No se pudo calcular sha256 para %s", photo_path)

    dimensions = _read_image_dimensions(photo_path)

    if dimensions:
        width, height = dimensions
        media_attributes = {"width": width, "height": height}

    session = SessionLocal()
    repository = ImageCaptureRepository(session)
    try:
        relative_path = _relative_photo_path(photo_path)
        payload = ImageCaptureCreate(
            filename=photo_path.name,
            relative_path=str(relative_path),
            absolute_path=str(photo_path.resolve()),
            captured_at=captured_at,
            capture_task_id=task_id or "unknown",
            quality=quality,
            file_format=_format_from_path(photo_path),
            file_source="local_camera",
            hash_sha256=hash_sha256,
            media_attributes=media_attributes,
            device_id=_resolve_device_id(),
            firmware_version=_resolve_firmware_version(),
            capture_metadata=extra_metadata or None,
        )
        capture_record = repository.create(payload)
        logger.info(
            "Captura registrada en DB: capture_id=%s task_id=%s file=%s format=%s size_bytes=%s captured_at=%s",
            capture_record.id,
            task_id or "unknown",
            photo_path,
            payload.file_format,
            _path_size_bytes(photo_path),
            captured_at.isoformat(),
        )
        return capture_record
    except Exception:
        logger.exception("No se pudo registrar metadatos de la imagen en la base de datos")
        session.rollback()
        return None
    finally:
        session.close()


def _update_xbee_dispatch_state(
    capture_id: uuid.UUID,
    *,
    status: str,
    task_id: str | None = None,
    error: str | None = None,
) -> None:
    ensure_db_initialized()
    session = SessionLocal()
    try:
        capture = session.get(ImageCapture, capture_id)
        if capture is None:
            return
        should_update = capture.xbee_status is None
        if should_update:
            capture.xbee_status = status
            capture.xbee_confirmed = False
            if status in {"pending", "disabled"}:
                capture.xbee_sent_at = None
            capture.xbee_last_error = error
        if task_id is not None and not capture.xbee_last_task_id:
            capture.xbee_last_task_id = task_id
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("No se pudo actualizar estado XBee en DB (capture_id=%s)", capture_id)
    finally:
        session.close()


_CAPTURE_LOCK_KEY = "adam:capture:in_flight"
_MOTOR_LOCK_KEY = "adam:motor:operation"
_LAST_ATTEMPT_KEY = "adam:capture:last_attempt_at"


def _capture_lock_ttl() -> int:
    raw = os.getenv("CAPTURE_IN_FLIGHT_TTL_SEC", "3600")
    try:
        ttl = int(raw)
    except ValueError:
        ttl = 3600
    return max(60, ttl)


def _acquire_capture_lock(token: str) -> bool:
    return acquire_distributed_lock(
        _CAPTURE_LOCK_KEY,
        token,
        ttl_sec=_capture_lock_ttl(),
        busy_log_message="Capture lock ocupado; se omite tick.",
    )


def _refresh_capture_lock(token: str) -> None:
    refresh_distributed_lock(_CAPTURE_LOCK_KEY, token, ttl_sec=_capture_lock_ttl())


def _release_capture_lock(token: str) -> None:
    release_distributed_lock(_CAPTURE_LOCK_KEY, token)


def _motor_lock_ttl() -> int:
    raw = os.getenv("CAPTURE_MOTOR_OPERATION_TTL_SEC", "3600")
    try:
        ttl = int(raw)
    except ValueError:
        ttl = 3600
    return max(60, ttl)


def _acquire_motor_lock(token: str) -> bool:
    return acquire_distributed_lock(
        _MOTOR_LOCK_KEY,
        token,
        ttl_sec=_motor_lock_ttl(),
        busy_log_message="Motor operation lock ocupado; se omite captura.",
    )


def _release_motor_lock(token: str) -> None:
    release_distributed_lock(_MOTOR_LOCK_KEY, token)


def _set_last_attempt_at(timestamp: dt.datetime) -> None:
    client = get_redis_client()
    if client is None:
        return
    try:
        client.set(_LAST_ATTEMPT_KEY, str(timestamp.timestamp()))
    except Exception as exc:
        logger.warning("No se pudo registrar last_attempt_at: %s", exc)


def _get_last_attempt_at() -> dt.datetime | None:
    client = get_redis_client()
    if client is None:
        return None
    try:
        raw = client.get(_LAST_ATTEMPT_KEY)
    except Exception as exc:
        logger.warning("No se pudo leer last_attempt_at: %s", exc)
        return None
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return dt.datetime.fromtimestamp(value, tz=dt.timezone.utc)


def _get_last_capture_completed_at() -> dt.datetime | None:
    if not ensure_db_initialized():
        return None
    session = SessionLocal()
    try:
        stmt = select(ImageCapture.captured_at).order_by(ImageCapture.captured_at.desc()).limit(1)
        return session.execute(stmt).scalar_one_or_none()
    except Exception as exc:
        logger.warning("No se pudo consultar última captura: %s", exc)
        return None
    finally:
        session.close()


def get_next_capture_due_at(*, now: dt.datetime | None = None) -> dt.datetime | None:
    interval_minutes = _get_dynamic_int_setting("CAPTURE_IMAGES_MINUTES", 3)
    if interval_minutes <= 0:
        return None

    current_time = now or dt.datetime.now(dt.timezone.utc)
    last_capture_at = _get_last_capture_completed_at()
    last_attempt_at = _get_last_attempt_at()
    updated_at = get_runtime_updated_at()

    if last_capture_at is None and updated_at is None:
        base_time = current_time
    else:
        candidates = [value for value in (last_capture_at, last_attempt_at, updated_at) if value is not None]
        base_time = max(candidates) if candidates else current_time

    return base_time + dt.timedelta(minutes=interval_minutes)


@shared_task(name="adam.tasks.capture.capture_single_image", bind=True)
def capture_single_image(self, lock_token: str | None = None) -> str:
    """Capture one still image and return the file path."""
    motor_lock_token: str | None = None
    try:
        if lock_token:
            _refresh_capture_lock(lock_token)
        # Count the scheduled task as an attempt even if the motor is currently busy.
        _set_last_attempt_at(dt.datetime.now(dt.timezone.utc))
        motor_lock_token = uuid.uuid4().hex
        if not _acquire_motor_lock(motor_lock_token):
            logger.warning("capture_single_image omitida: motor ocupado.")
            return "busy: motor lock"

        host = _get_setting("CAPTURE_HOST", "http://localhost:8076").rstrip("/")
        abort_message = _abort_for_safety_trip(host, stage="capture_start")
        if abort_message:
            return abort_message
        task_id = getattr(self.request, "id", None)
        xbee_agent_enabled = os.getenv("ARU_XBEE_AGENT_ENABLED", "0").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        if not _camera_available(host):
            _enqueue_camera_alarm(host, getattr(self.request, "id", None))
            logger.warning("Cámara no disponible. Omitiendo motor, esperas y captura.")
            return "skipped: camera unavailable"
        quality = int(_get_setting("CAPTURE_QUALITY", "90"))
        output_dir = Path(_get_setting("CAPTURE_OUTPUT_DIR", str(DEFAULT_OUTPUT_DIR)))
        motor_speed = max(
            0.0,
            min(1.0, _get_dynamic_float_setting("CAPTURE_MOTOR_SPEED", DEFAULT_MOTOR_SPEED)),
        )
        forward_duration = max(
            0.0,
            _get_dynamic_float_setting("CAPTURE_MOTOR_FORWARD_DURATION", DEFAULT_FORWARD_DURATION),
        )
        backward_duration = max(
            0.0,
            _get_dynamic_float_setting("CAPTURE_MOTOR_BACKWARD_DURATION", forward_duration),
        )
        wait_after_forward = max(
            0.0,
            _get_dynamic_float_setting("CAPTURE_MOTOR_WAIT_AFTER_FORWARD", DEFAULT_WAIT_AFTER_FORWARD),
        )
        wait_before_backward = max(
            0.0,
            _get_dynamic_float_setting("CAPTURE_MOTOR_WAIT_BEFORE_BACKWARD", DEFAULT_WAIT_BEFORE_BACKWARD),
        )
        calibration = load_motor_calibration()
        use_calibration = calibration is not None and calibration.park_target_deg > 0.0
        forward_result: MotorMotionResult | None = None
        backward_result: MotorMotionResult | None = None
        motor_advanced = False

        output_dir.mkdir(parents=True, exist_ok=True)
        url = build_url(host, quality)
        stored_format = _capture_store_format()
        xbee_snapshot = get_effective_xbee_config()
        logger.info(
            "Capture cycle start task_id=%s host=%s quality=%s output_dir=%s stored_format=%s "
            "xbee_enabled=%s send_captures=%s send_alarms=%s image_mode=%s image_max_attempts=%s "
            "xbee_agent_enabled=%s",
            task_id,
            host,
            quality,
            output_dir,
            stored_format,
            xbee_snapshot.get("xbee_enabled"),
            xbee_snapshot.get("send_captures"),
            xbee_snapshot.get("send_alarms"),
            xbee_snapshot.get("image_mode"),
            xbee_snapshot.get("image_max_attempts"),
            xbee_agent_enabled,
        )
        if not _camera_still_preflight_ok(url):
            _enqueue_camera_alarm(host, getattr(self.request, "id", None))
            logger.warning("Still no disponible antes de mover motor. Omitiendo motor, esperas y captura.")
            return "skipped: camera still unavailable"

        if forward_duration > 0:
            if use_calibration and calibration is not None:
                logger.info(
                    "Activando motor adelante con calibración (objetivo %.2f deg, timeout %.2fs, velocidad %.2f)",
                    calibration.park_target_deg,
                    forward_duration,
                    motor_speed,
                )
                forward_result = _run_forward_with_calibration(host, motor_speed, forward_duration, calibration)
                if forward_result.stopped_by_target:
                    logger.info(
                        "Motor adelante detenido por objetivo encoder tras %.2fs.",
                        forward_result.actual_duration,
                    )
                elif forward_result.stopped_by_guard:
                    logger.info(
                        "Motor adelante detenido por GPIO guard tras %.2fs.",
                        forward_result.actual_duration,
                    )
                elif forward_result.stop_reason == "timeout":
                    logger.warning(
                        "Motor adelante agotó timeout de %.2fs sin llegar a home.",
                        forward_duration,
                    )
                encoder_progress = _format_encoder_progress(forward_result.encoder_reading)
                if encoder_progress:
                    logger.info("Encoder final de avance | %s", encoder_progress)
            else:
                logger.info(
                    "Activando motor adelante durante %.2fs (velocidad %.2f)",
                    forward_duration,
                    motor_speed,
                )
                forward_result = _run_forward_with_gpio_guard(host, motor_speed, forward_duration)

            abort_message = _abort_for_safety_trip(host, stage="after_forward")
            if abort_message:
                return abort_message
            if not use_calibration and forward_result.stopped_by_guard:
                logger.info("Motor detenido por GPIO guard antes de completar el tiempo.")
                backward_duration = forward_result.actual_duration
                logger.info(
                    "Ajustando duración de retroceso a %.2fs por detención temprana.",
                    backward_duration,
                )
            motor_advanced = forward_result.actual_duration > 0.0
        if wait_after_forward > 0:
            logger.info("Esperando %.2fs tras mover adelante", wait_after_forward)
            if not _sleep_with_safety_trip(host, wait_after_forward, stage="wait_after_forward"):
                return "skipped: safety trip (wait_after_forward)"

        abort_message = _abort_for_safety_trip(host, stage="before_capture")
        if abort_message:
            return abort_message

        validation_min_bytes = _capture_validation_min_bytes_setting(file_format=stored_format)
        validation_max_bytes = _capture_validation_max_bytes_setting(file_format=stored_format)
        validation_retries = _capture_validation_retry_count_setting()
        validation_retry_delay = _capture_validation_retry_delay_setting()
        photo_path: Path | None = None
        captured_at: dt.datetime | None = None
        capture_skipped_reason: str | None = None
        capture_attempts_used = 0
        last_invalid_capture: CaptureSizeValidationResult | None = None

        try:
            total_capture_attempts = max(1, validation_retries + 1)
            for capture_attempt in range(1, total_capture_attempts + 1):
                if capture_attempt > 1:
                    abort_message = _abort_for_safety_trip(host, stage="before_capture_retry")
                    if abort_message:
                        return abort_message
                logger.info(
                    "Capturing still image via %s (attempt %s/%s)",
                    url,
                    capture_attempt,
                    total_capture_attempts,
                )
                candidate_photo_path, candidate_captured_at = capture_photo(output_dir, url)
                if stored_format == "avif":
                    avif_speed = _avif_speed_setting()
                    avif_quality = _avif_quality_setting(capture_quality=quality)
                    try:
                        avif_path = _convert_to_avif(
                            source_path=candidate_photo_path,
                            quality=avif_quality,
                            avif_speed=avif_speed,
                        )
                    except Exception:
                        logger.exception("No se pudo convertir %s a AVIF", candidate_photo_path)
                        raise
                    try:
                        candidate_photo_path.unlink()
                    except OSError as exc:
                        logger.warning("No se pudo eliminar JPEG original %s: %s", candidate_photo_path, exc)
                    candidate_photo_path = avif_path

                validation = _validate_capture_size(
                    candidate_photo_path,
                    min_bytes=validation_min_bytes,
                    max_bytes=validation_max_bytes,
                )
                if validation.valid:
                    photo_path = candidate_photo_path
                    captured_at = candidate_captured_at
                    capture_attempts_used = capture_attempt
                    break

                last_invalid_capture = validation
                out_of_band_label = "below_min" if validation.reason == "below_min" else "above_max"
                logger.warning(
                    "Captura descartada por tamaño fuera de banda (%s): %s bytes (min=%s max=%s intento=%s/%s).",
                    out_of_band_label,
                    validation.size_bytes,
                    validation.min_bytes,
                    validation.max_bytes,
                    capture_attempt,
                    total_capture_attempts,
                )
                _unlink_capture_file(candidate_photo_path)

                if capture_attempt >= total_capture_attempts:
                    capture_skipped_reason = "skipped: capture out of band"
                    logger.warning(
                        "No se obtuvo una captura válida tras %s intento(s). Último tamaño=%s bytes reason=%s.",
                        total_capture_attempts,
                        validation.size_bytes,
                        out_of_band_label,
                    )
                    break

                logger.info(
                    "Reintentando captura por tamaño fuera de banda en %.2fs (%s/%s).",
                    validation_retry_delay,
                    capture_attempt + 1,
                    total_capture_attempts,
                )
                if not _sleep_with_safety_trip(
                    host,
                    validation_retry_delay,
                    stage="capture_validation_retry_delay",
                ):
                    return "skipped: safety trip (capture_validation_retry_delay)"

            if capture_skipped_reason is None:
                if photo_path is None or captured_at is None:
                    raise RuntimeError("No se obtuvo captura válida tras la validación por tamaño.")

                metadata: dict[str, Any] = {
                    "motor_speed": motor_speed,
                    "forward_duration": forward_duration,
                    "backward_duration": backward_duration,
                    "wait_after_forward": wait_after_forward,
                    "wait_before_backward": wait_before_backward,
                    "host": host,
                    "device_id": _resolve_device_id(),
                    "firmware_version": _resolve_firmware_version(),
                    "motor_calibration_active": use_calibration,
                    "motor_forward_stop_reason": forward_result.stop_reason if forward_result else None,
                    "motor_forward_actual_duration": forward_result.actual_duration if forward_result else None,
                    "motor_forward_encoder_fallback": forward_result.encoder_fallback_used if forward_result else False,
                    "motor_park_total_deg": calibration.park_total_deg if calibration else None,
                    "still_capture_attempts": capture_attempts_used or 1,
                    "still_out_of_band_retries": max(0, (capture_attempts_used or 1) - 1),
                    "still_validation_min_bytes": validation_min_bytes or None,
                    "still_validation_max_bytes": validation_max_bytes or None,
                    "still_last_invalid_reason": last_invalid_capture.reason if last_invalid_capture else None,
                    "still_last_invalid_size_bytes": last_invalid_capture.size_bytes if last_invalid_capture else None,
                }
                capture_record = _persist_capture_metadata(
                    photo_path=photo_path,
                    captured_at=captured_at,
                    task_id=task_id,
                    quality=quality,
                    extra_metadata=metadata,
                )
                if capture_record is not None:
                    if xbee_capture_enabled():
                        if xbee_agent_enabled:
                            _update_xbee_dispatch_state(capture_record.id, status="pending")
                            logger.info(
                                "Captura marcada para envío XBee por agent: capture_id=%s task_id=%s image_mode=%s image_max_attempts=%s",
                                capture_record.id,
                                task_id,
                                xbee_snapshot.get("image_mode"),
                                xbee_snapshot.get("image_max_attempts"),
                            )
                        else:
                            try:
                                from adam.tasks.xbee import send_image_capture

                                result = send_image_capture.delay(str(capture_record.id))
                                _update_xbee_dispatch_state(
                                    capture_record.id, status="pending", task_id=getattr(result, "id", None)
                                )
                                logger.info(
                                    "Captura encolada para envío XBee directo: capture_id=%s capture_task_id=%s xbee_task_id=%s image_mode=%s image_max_attempts=%s",
                                    capture_record.id,
                                    task_id,
                                    getattr(result, "id", None),
                                    xbee_snapshot.get("image_mode"),
                                    xbee_snapshot.get("image_max_attempts"),
                                )
                            except Exception as exc:
                                logger.exception("No se pudo despachar envío XBee para capture_id=%s", capture_record.id)
                                _update_xbee_dispatch_state(capture_record.id, status="failed", error=str(exc))
                    else:
                        _update_xbee_dispatch_state(capture_record.id, status="disabled")
                        logger.info(
                            "Captura guardada con envío XBee deshabilitado: capture_id=%s task_id=%s",
                            capture_record.id,
                            task_id,
                        )
        except Exception:
            if motor_advanced and backward_duration > 0:
                abort_message = _abort_for_safety_trip(host, stage="capture_failure_before_backward")
                if abort_message:
                    logger.warning(
                        "Captura falló tras mover motor adelante; se omite retroceso compensatorio: %s",
                        abort_message,
                    )
                else:
                    try:
                        logger.warning(
                            "Captura falló tras mover motor adelante. Ejecutando retroceso compensatorio."
                        )
                        backward_result = _run_backward_motion(
                            host,
                            motor_speed=motor_speed,
                            backward_duration=backward_duration,
                            use_calibration=use_calibration,
                            calibration=calibration,
                        )
                    except Exception:
                        logger.exception("No se pudo ejecutar retroceso compensatorio tras fallo de captura.")
            raise
        if wait_before_backward > 0:
            logger.info("Esperando %.2fs antes de retroceder", wait_before_backward)
            if not _sleep_with_safety_trip(host, wait_before_backward, stage="wait_before_backward"):
                return "skipped: safety trip (wait_before_backward)"
        abort_message = _abort_for_safety_trip(host, stage="before_backward")
        if abort_message:
            return abort_message
        backward_result = _run_backward_motion(
            host,
            motor_speed=motor_speed,
            backward_duration=backward_duration,
            use_calibration=use_calibration,
            calibration=calibration,
        )
        if capture_skipped_reason is not None:
            return capture_skipped_reason
        if photo_path is None:
            raise RuntimeError("No hay ruta de imagen válida al finalizar la captura.")
        logger.info("Image stored at %s", photo_path)
        return str(photo_path)
    finally:
        if motor_lock_token:
            _release_motor_lock(motor_lock_token)
        if lock_token:
            _release_capture_lock(lock_token)


@shared_task(name="adam.tasks.capture.capture_tick", bind=True)
def capture_tick(self, reason: str | None = None) -> str:
    """Periodic scheduler tick that enqueues captures when due."""
    if safety_trip_active():
        logger.warning("capture_tick omitido por safety trip activo.")
        return "safety_trip"

    due_at = get_next_capture_due_at()
    interval_minutes = _get_dynamic_int_setting("CAPTURE_IMAGES_MINUTES", 3)
    if due_at is None or interval_minutes <= 0:
        logger.info("capture_tick deshabilitado (intervalo=%s).", interval_minutes)
        return "disabled"

    now = dt.datetime.now(dt.timezone.utc)
    if now < due_at:
        if reason:
            logger.info(
                "capture_tick (%s): no due. due_at=%s",
                reason,
                due_at,
            )
        return "not_due"

    lock_token = uuid.uuid4().hex
    if not _acquire_capture_lock(lock_token):
        return "busy"

    try:
        capture_single_image.delay(lock_token=lock_token)
    except Exception:
        _release_capture_lock(lock_token)
        logger.exception("No se pudo encolar captura")
        return "enqueue_failed"
    logger.info(
        "capture_tick scheduled (reason=%s interval=%s due_at=%s)",
        reason,
        interval_minutes,
        due_at,
    )
    return "scheduled"
