from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None

logger = logging.getLogger(__name__)

_RUNTIME_ENV = "ADAM_RUNTIME_CONFIG_PATH"
_DEFAULT_RUNTIME_PATH = Path(__file__).resolve().parent / "config" / "runtime.json"

def _resolve_ecuador_tz() -> timezone:
    if ZoneInfo is None:
        return timezone(timedelta(hours=-5))
    try:
        return ZoneInfo("America/Guayaquil")
    except Exception:
        return timezone(timedelta(hours=-5))


_ECUADOR_TZ = _resolve_ecuador_tz()

_CACHE_MTIME: float | None = None
_CACHE_DATA: dict[str, Any] | None = None
DELETE_RUNTIME_PARAM = object()


def get_runtime_config_path() -> Path:
    raw = os.getenv(_RUNTIME_ENV)
    if raw:
        return Path(raw).expanduser().resolve()
    return _DEFAULT_RUNTIME_PATH


def _default_runtime_payload() -> dict[str, Any]:
    return {"updated_at": None, "params": {}}


def _read_runtime_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return _default_runtime_payload()
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        logger.warning("No se pudo leer runtime config %s: %s", path, exc)
        return _default_runtime_payload()
    if not raw:
        return _default_runtime_payload()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("runtime.json inválido (%s): %s", path, exc)
        return _default_runtime_payload()
    if not isinstance(payload, dict):
        return _default_runtime_payload()
    params = payload.get("params")
    if not isinstance(params, dict):
        payload["params"] = {}
    if "updated_at" not in payload:
        payload["updated_at"] = None
    return payload


def load_runtime_config() -> dict[str, Any]:
    global _CACHE_MTIME, _CACHE_DATA
    path = get_runtime_config_path()
    try:
        stat = path.stat()
        mtime = stat.st_mtime
    except OSError:
        mtime = None

    if _CACHE_DATA is not None and _CACHE_MTIME == mtime:
        return dict(_CACHE_DATA)

    payload = _read_runtime_config(path)
    _CACHE_MTIME = mtime
    _CACHE_DATA = dict(payload)
    return dict(payload)


def _write_runtime_config(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(path)

    # Update cache to avoid re-read.
    global _CACHE_MTIME, _CACHE_DATA
    try:
        _CACHE_MTIME = path.stat().st_mtime
    except OSError:
        _CACHE_MTIME = None
    _CACHE_DATA = dict(payload)


def get_runtime_param(name: str) -> Any | None:
    payload = load_runtime_config()
    params = payload.get("params") or {}
    if not isinstance(params, dict):
        return None
    return params.get(name)


def get_runtime_updated_at() -> datetime | None:
    payload = load_runtime_config()
    updated_at = payload.get("updated_at")
    if not updated_at:
        return None
    if isinstance(updated_at, datetime):
        return updated_at
    try:
        parsed = datetime.fromisoformat(str(updated_at))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_ECUADOR_TZ)
    return parsed


def _coerce_float(name: str, value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    raw = str(value).strip()
    if raw == "":
        raise ValueError(f"{name} vacío")
    return float(raw)


def _coerce_int(name: str, value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} inválido")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        raise ValueError(f"{name} debe ser entero")
    raw = str(value).strip()
    if raw == "":
        raise ValueError(f"{name} vacío")
    try:
        return int(raw, 10)
    except ValueError as exc:
        try:
            float_value = float(raw)
        except ValueError as inner:
            raise ValueError(f"{name} inválido") from inner
        if float_value.is_integer():
            return int(float_value)
        raise ValueError(f"{name} debe ser entero") from exc


def _normalize_motor_speed(value: Any) -> float:
    speed = _coerce_float("CAPTURE_MOTOR_SPEED", value)
    if 1.0 < speed <= 100.0:
        speed = speed / 100.0
    if speed < 0.0 or speed > 1.0:
        raise ValueError("CAPTURE_MOTOR_SPEED fuera de rango (0-1)")
    return float(speed)


def _normalize_non_negative_float(name: str, value: Any) -> float:
    parsed = _coerce_float(name, value)
    if parsed < 0.0:
        raise ValueError(f"{name} debe ser >= 0")
    return float(parsed)


def _normalize_timeout(name: str, value: Any) -> float:
    parsed = _coerce_float(name, value)
    if parsed < 0.1:
        raise ValueError(f"{name} debe ser >= 0.1")
    return float(parsed)


def _normalize_capture_minutes(value: Any) -> int:
    minutes = _coerce_int("CAPTURE_IMAGES_MINUTES", value)
    if minutes < 1:
        raise ValueError("CAPTURE_IMAGES_MINUTES debe ser >= 1")
    return minutes


def _normalize_bool(name: str, value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value in (0, 0.0):
            return False
        if value in (1, 1.0):
            return True
        raise ValueError(f"{name} debe ser booleano")
    raw = str(value).strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} debe ser booleano")


def _normalize_xbee_image_mode(value: Any) -> str:
    mode = str(value).strip().lower()
    if mode not in {"none", "thumbnail", "full"}:
        raise ValueError("ARU_XBEE_IMAGE_MODE debe ser none|thumbnail|full")
    return mode


def _normalize_positive_float(name: str, value: Any) -> float:
    parsed = _coerce_float(name, value)
    if parsed <= 0.0:
        raise ValueError(f"{name} debe ser > 0")
    return float(parsed)


def _normalize_positive_int(name: str, value: Any) -> int:
    parsed = _coerce_int(name, value)
    if parsed <= 0:
        raise ValueError(f"{name} debe ser >= 1")
    return parsed


def _normalize_non_negative_int(name: str, value: Any) -> int:
    parsed = _coerce_int(name, value)
    if parsed < 0:
        raise ValueError(f"{name} debe ser >= 0")
    return parsed


def _normalize_iso_datetime(name: str, value: Any) -> str:
    raw = str(value).strip()
    if not raw:
        raise ValueError(f"{name} vacío")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"{name} debe ser ISO8601") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.isoformat()


_PARAM_NORMALIZERS: dict[str, callable] = {
    "CAPTURE_MOTOR_SPEED": _normalize_motor_speed,
    "CAPTURE_MOTOR_FORWARD_DURATION": lambda v: _normalize_non_negative_float(
        "CAPTURE_MOTOR_FORWARD_DURATION", v
    ),
    "CAPTURE_MOTOR_BACKWARD_DURATION": lambda v: _normalize_non_negative_float(
        "CAPTURE_MOTOR_BACKWARD_DURATION", v
    ),
    "CAPTURE_MOTOR_WAIT_AFTER_FORWARD": lambda v: _normalize_non_negative_float(
        "CAPTURE_MOTOR_WAIT_AFTER_FORWARD", v
    ),
    "CAPTURE_MOTOR_WAIT_BEFORE_BACKWARD": lambda v: _normalize_non_negative_float(
        "CAPTURE_MOTOR_WAIT_BEFORE_BACKWARD", v
    ),
    "CAPTURE_MOTOR_GUARD_POLL_SEC": lambda v: _normalize_non_negative_float(
        "CAPTURE_MOTOR_GUARD_POLL_SEC", v
    ),
    "CAPTURE_MOTOR_BACKWARD_GUARD_POLL_SEC": lambda v: _normalize_non_negative_float(
        "CAPTURE_MOTOR_BACKWARD_GUARD_POLL_SEC", v
    ),
    "CAPTURE_IMAGES_MINUTES": _normalize_capture_minutes,
    "CAPTURE_HEALTH_TIMEOUT_SEC": lambda v: _normalize_timeout("CAPTURE_HEALTH_TIMEOUT_SEC", v),
    "CAPTURE_REQUEST_TIMEOUT_SEC": lambda v: _normalize_timeout("CAPTURE_REQUEST_TIMEOUT_SEC", v),
    "ARU_XBEE_ENABLED": lambda v: _normalize_bool("ARU_XBEE_ENABLED", v),
    "ARU_XBEE_SEND_CAPTURES": lambda v: _normalize_bool("ARU_XBEE_SEND_CAPTURES", v),
    "ARU_XBEE_SEND_ALARMS": lambda v: _normalize_bool("ARU_XBEE_SEND_ALARMS", v),
    "ARU_XBEE_IMAGE_MODE": _normalize_xbee_image_mode,
    "ARU_XBEE_IMAGE_MAX_ATTEMPTS": lambda v: _normalize_positive_int("ARU_XBEE_IMAGE_MAX_ATTEMPTS", v),
    "SAFETY_CURRENT_LIMIT_A": lambda v: _normalize_positive_float("SAFETY_CURRENT_LIMIT_A", v),
    "SAFETY_GUARDIAN_TRIGGER_COUNT": lambda v: _normalize_positive_int(
        "SAFETY_GUARDIAN_TRIGGER_COUNT", v
    ),
    "SAFETY_TRIP_ACTIVE": lambda v: _normalize_bool("SAFETY_TRIP_ACTIVE", v),
    "CAPTURE_MOTOR_HOME_RAW_ANGLE": lambda v: _normalize_non_negative_int("CAPTURE_MOTOR_HOME_RAW_ANGLE", v),
    "CAPTURE_MOTOR_HOME_SET_AT": lambda v: _normalize_iso_datetime("CAPTURE_MOTOR_HOME_SET_AT", v),
    "CAPTURE_MOTOR_TRAVEL_REQUESTED_TURNS": lambda v: _normalize_non_negative_float(
        "CAPTURE_MOTOR_TRAVEL_REQUESTED_TURNS", v
    ),
    "CAPTURE_MOTOR_TRAVEL_REQUESTED_TOTAL_DEG": lambda v: _normalize_non_negative_float(
        "CAPTURE_MOTOR_TRAVEL_REQUESTED_TOTAL_DEG", v
    ),
    "CAPTURE_MOTOR_PARK_TOTAL_DEG": lambda v: _coerce_float("CAPTURE_MOTOR_PARK_TOTAL_DEG", v),
    "CAPTURE_MOTOR_PARK_TURNS": lambda v: _coerce_int("CAPTURE_MOTOR_PARK_TURNS", v),
    "CAPTURE_MOTOR_PARK_ANGLE_DEG": lambda v: _normalize_non_negative_float("CAPTURE_MOTOR_PARK_ANGLE_DEG", v),
    "CAPTURE_MOTOR_ENCODER_TOLERANCE_DEG": lambda v: _normalize_non_negative_float(
        "CAPTURE_MOTOR_ENCODER_TOLERANCE_DEG", v
    ),
}


def _apply_safety_trip_runtime_update(current_params: dict[str, Any], active: bool) -> None:
    current_params["SAFETY_TRIP_ACTIVE"] = bool(active)
    if active:
        current_params["SAFETY_TRIP_REASON"] = "manual safety trip"
        current_params["SAFETY_TRIP_SOURCE"] = "runtime-config"
        current_params["SAFETY_TRIP_AT"] = datetime.now(timezone.utc).isoformat()
        return

    for key in (
        "SAFETY_TRIP_REASON",
        "SAFETY_TRIP_SOURCE",
        "SAFETY_TRIP_AT",
        "SAFETY_TRIP_CURRENT_A",
        "SAFETY_TRIP_VOLTAGE_V",
        "SAFETY_TRIP_POWER_W",
        "SAFETY_TRIP_LIMIT_A",
    ):
        current_params.pop(key, None)


def apply_runtime_updates(params: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    if not isinstance(params, dict):
        return {}, ["params inválidos"]

    applied: dict[str, Any] = {}
    errors: list[str] = []
    for key, value in params.items():
        normalizer = _PARAM_NORMALIZERS.get(key)
        if normalizer is None:
            errors.append(f"Parametro no permitido: {key}")
            continue
        try:
            normalized = normalizer(value)
        except Exception as exc:
            errors.append(f"{key}: {exc}")
            continue
        applied[key] = normalized

    if not applied:
        if errors:
            logger.warning("Config runtime rechazada: %s", errors)
        return {}, errors

    payload = load_runtime_config()
    current_params = payload.get("params") or {}
    if not isinstance(current_params, dict):
        current_params = {}

    for key, value in applied.items():
        if key == "SAFETY_TRIP_ACTIVE":
            _apply_safety_trip_runtime_update(current_params, bool(value))
            continue
        current_params[key] = value
    payload["params"] = current_params
    if "CAPTURE_IMAGES_MINUTES" in applied:
        payload["updated_at"] = datetime.now(_ECUADOR_TZ).isoformat()

    _write_runtime_config(get_runtime_config_path(), payload)
    logger.info("Config runtime aplicada: %s", applied)
    if errors:
        logger.warning("Config runtime con advertencias: %s", errors)
    return applied, errors


def get_runtime_float(name: str) -> float | None:
    value = get_runtime_param(name)
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def get_runtime_int(name: str) -> int | None:
    value = get_runtime_param(name)
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def get_runtime_bool(name: str) -> bool | None:
    value = get_runtime_param(name)
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    raw = str(value).strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return None


def get_runtime_str(name: str) -> str | None:
    value = get_runtime_param(name)
    if value is None:
        return None
    return str(value)


def set_runtime_params(
    params: dict[str, Any],
    *,
    touch_updated_at: bool = False,
) -> dict[str, Any]:
    if not isinstance(params, dict):
        raise TypeError("params debe ser un dict")

    payload = load_runtime_config()
    current_params = payload.get("params") or {}
    if not isinstance(current_params, dict):
        current_params = {}

    for key, value in params.items():
        if value is DELETE_RUNTIME_PARAM:
            current_params.pop(key, None)
        else:
            current_params[key] = value
    payload["params"] = current_params
    if touch_updated_at:
        payload["updated_at"] = datetime.now(_ECUADOR_TZ).isoformat()

    _write_runtime_config(get_runtime_config_path(), payload)
    return dict(payload)

