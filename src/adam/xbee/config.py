from __future__ import annotations

import os
from typing import Any

from adam.runtime_config import get_runtime_bool, get_runtime_int, get_runtime_str

_SUPPORTED_IMAGE_MODES = {"none", "thumbnail", "full"}
_DEFAULT_IMAGE_MAX_ATTEMPTS = 5


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _normalize_image_mode(value: Any) -> str | None:
    if value is None:
        return None
    mode = str(value).strip().lower()
    if mode in _SUPPORTED_IMAGE_MODES:
        return mode
    return None


def _resolve_bool(name: str, default: bool) -> tuple[bool, str]:
    runtime_value = get_runtime_bool(name)
    if runtime_value is not None:
        return runtime_value, "runtime"

    env_value = os.getenv(name)
    if env_value is not None and env_value.strip() != "":
        return _truthy(env_value), "env"

    return bool(default), "default"


def _resolve_positive_int(name: str, default: int) -> tuple[int, str]:
    runtime_value = get_runtime_int(name)
    if runtime_value is not None and runtime_value >= 1:
        return runtime_value, "runtime"

    env_value = os.getenv(name)
    if env_value is not None and env_value.strip() != "":
        try:
            parsed = int(env_value, 10)
        except ValueError:
            parsed = None
        if parsed is not None and parsed >= 1:
            return parsed, "env"

    return int(default), "default"


def resolve_xbee_enabled() -> tuple[bool, str]:
    return _resolve_bool("ARU_XBEE_ENABLED", False)


def resolve_xbee_send_captures() -> tuple[bool, str]:
    enabled, _ = resolve_xbee_enabled()
    configured, source = _resolve_bool("ARU_XBEE_SEND_CAPTURES", enabled)
    return enabled and configured, source


def resolve_xbee_send_alarms() -> tuple[bool, str]:
    enabled, _ = resolve_xbee_enabled()
    configured, source = _resolve_bool("ARU_XBEE_SEND_ALARMS", enabled)
    return enabled and configured, source


def resolve_xbee_image_mode() -> tuple[str, str]:
    runtime_value = _normalize_image_mode(get_runtime_str("ARU_XBEE_IMAGE_MODE"))
    if runtime_value is not None:
        return runtime_value, "runtime"

    env_value = _normalize_image_mode(os.getenv("ARU_XBEE_IMAGE_MODE"))
    if env_value is not None:
        return env_value, "env"

    return "thumbnail", "default"


def resolve_xbee_image_max_attempts() -> tuple[int, str]:
    return _resolve_positive_int("ARU_XBEE_IMAGE_MAX_ATTEMPTS", _DEFAULT_IMAGE_MAX_ATTEMPTS)


def xbee_enabled() -> bool:
    value, _ = resolve_xbee_enabled()
    return value


def xbee_capture_enabled() -> bool:
    value, _ = resolve_xbee_send_captures()
    return value


def xbee_alarm_enabled() -> bool:
    value, _ = resolve_xbee_send_alarms()
    return value


def xbee_image_mode() -> str:
    value, _ = resolve_xbee_image_mode()
    return value


def xbee_image_max_attempts() -> int:
    value, _ = resolve_xbee_image_max_attempts()
    return value


def get_effective_xbee_config() -> dict[str, Any]:
    enabled, enabled_source = resolve_xbee_enabled()
    send_captures, captures_source = resolve_xbee_send_captures()
    send_alarms, alarms_source = resolve_xbee_send_alarms()
    image_mode_value, image_mode_source = resolve_xbee_image_mode()
    image_max_attempts_value, image_max_attempts_source = resolve_xbee_image_max_attempts()
    return {
        "xbee_enabled": enabled,
        "send_captures": send_captures,
        "send_alarms": send_alarms,
        "image_mode": image_mode_value,
        "image_max_attempts": image_max_attempts_value,
        "sources": {
            "xbee_enabled": enabled_source,
            "send_captures": captures_source,
            "send_alarms": alarms_source,
            "image_mode": image_mode_source,
            "image_max_attempts": image_max_attempts_source,
        },
    }
