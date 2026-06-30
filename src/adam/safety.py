from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone

from adam.runtime_config import (
    DELETE_RUNTIME_PARAM,
    get_runtime_bool,
    get_runtime_float,
    get_runtime_int,
    get_runtime_str,
    set_runtime_params,
)

DEFAULT_SAFETY_CURRENT_LIMIT_A = 3.0
DEFAULT_SAFETY_GUARDIAN_POLL_SEC = 0.5
DEFAULT_SAFETY_GUARDIAN_TRIGGER_COUNT = 3
DEFAULT_SAFETY_GUARDIAN_ALARM_ENABLED = True


def _env_float(name: str) -> float | None:
    raw = os.getenv(name)
    if raw is None:
        return None
    try:
        return float(raw.strip())
    except (TypeError, ValueError):
        return None


def _env_int(name: str) -> int | None:
    raw = os.getenv(name)
    if raw is None:
        return None
    try:
        return int(raw.strip(), 10)
    except (TypeError, ValueError):
        return None


def _env_bool(name: str) -> bool | None:
    raw = os.getenv(name)
    if raw is None:
        return None
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return None


def get_safety_current_limit_a() -> float:
    runtime_value = get_runtime_float("SAFETY_CURRENT_LIMIT_A")
    if runtime_value is not None and runtime_value > 0.0:
        return float(runtime_value)
    env_value = _env_float("SAFETY_CURRENT_LIMIT_A")
    if env_value is not None and env_value > 0.0:
        return float(env_value)
    return DEFAULT_SAFETY_CURRENT_LIMIT_A


def get_safety_guardian_poll_sec() -> float:
    env_value = _env_float("SAFETY_GUARDIAN_POLL_SEC")
    if env_value is not None and env_value > 0.0:
        return float(env_value)
    return DEFAULT_SAFETY_GUARDIAN_POLL_SEC


def get_safety_guardian_trigger_count() -> int:
    runtime_value = get_runtime_int("SAFETY_GUARDIAN_TRIGGER_COUNT")
    if runtime_value is not None and runtime_value > 0:
        return int(runtime_value)
    env_value = _env_int("SAFETY_GUARDIAN_TRIGGER_COUNT")
    if env_value is not None and env_value > 0:
        return int(env_value)
    return DEFAULT_SAFETY_GUARDIAN_TRIGGER_COUNT


def safety_guardian_alarm_enabled() -> bool:
    env_value = _env_bool("SAFETY_GUARDIAN_ALARM_ENABLED")
    if env_value is not None:
        return env_value
    return DEFAULT_SAFETY_GUARDIAN_ALARM_ENABLED


@dataclass(frozen=True)
class SafetyTripState:
    active: bool
    reason: str | None
    source: str | None
    tripped_at: str | None
    current_limit_a: float
    guardian_poll_sec: float
    guardian_trigger_count: int
    guardian_alarm_enabled: bool

    def to_dict(self) -> dict[str, object | None]:
        return {
            "active": self.active,
            "reason": self.reason,
            "source": self.source,
            "tripped_at": self.tripped_at,
            "current_limit_a": self.current_limit_a,
            "guardian_poll_sec": self.guardian_poll_sec,
            "guardian_trigger_count": self.guardian_trigger_count,
            "guardian_alarm_enabled": self.guardian_alarm_enabled,
        }


def get_safety_trip_state() -> SafetyTripState:
    return SafetyTripState(
        active=bool(get_runtime_bool("SAFETY_TRIP_ACTIVE") or False),
        reason=get_runtime_str("SAFETY_TRIP_REASON"),
        source=get_runtime_str("SAFETY_TRIP_SOURCE"),
        tripped_at=get_runtime_str("SAFETY_TRIP_AT"),
        current_limit_a=get_safety_current_limit_a(),
        guardian_poll_sec=get_safety_guardian_poll_sec(),
        guardian_trigger_count=get_safety_guardian_trigger_count(),
        guardian_alarm_enabled=safety_guardian_alarm_enabled(),
    )


def safety_trip_active() -> bool:
    return get_safety_trip_state().active


def trip_safety(
    *,
    reason: str,
    source: str,
) -> tuple[bool, SafetyTripState]:
    current_state = get_safety_trip_state()
    if current_state.active:
        return False, current_state

    set_runtime_params(
        {
            "SAFETY_TRIP_ACTIVE": True,
            "SAFETY_TRIP_REASON": (reason or "").strip() or "safety_trip",
            "SAFETY_TRIP_SOURCE": (source or "").strip() or "unknown",
            "SAFETY_TRIP_AT": datetime.now(timezone.utc).isoformat(),
            "SAFETY_TRIP_CURRENT_A": DELETE_RUNTIME_PARAM,
            "SAFETY_TRIP_VOLTAGE_V": DELETE_RUNTIME_PARAM,
            "SAFETY_TRIP_POWER_W": DELETE_RUNTIME_PARAM,
            "SAFETY_TRIP_LIMIT_A": DELETE_RUNTIME_PARAM,
        }
    )
    return True, get_safety_trip_state()


def reset_safety_trip() -> SafetyTripState:
    set_runtime_params(
        {
            "SAFETY_TRIP_ACTIVE": False,
            "SAFETY_TRIP_REASON": DELETE_RUNTIME_PARAM,
            "SAFETY_TRIP_SOURCE": DELETE_RUNTIME_PARAM,
            "SAFETY_TRIP_AT": DELETE_RUNTIME_PARAM,
            "SAFETY_TRIP_CURRENT_A": DELETE_RUNTIME_PARAM,
            "SAFETY_TRIP_VOLTAGE_V": DELETE_RUNTIME_PARAM,
            "SAFETY_TRIP_POWER_W": DELETE_RUNTIME_PARAM,
            "SAFETY_TRIP_LIMIT_A": DELETE_RUNTIME_PARAM,
        }
    )
    return get_safety_trip_state()
