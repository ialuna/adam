from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass

from adam.runtime_config import (
    get_runtime_float,
    get_runtime_int,
    get_runtime_str,
    set_runtime_params,
)
from adam.sensors.as5600 import AS5600_MAX_VALUE

HOME_RAW_ANGLE_KEY = "CAPTURE_MOTOR_HOME_RAW_ANGLE"
HOME_SET_AT_KEY = "CAPTURE_MOTOR_HOME_SET_AT"
TRAVEL_REQUESTED_TURNS_KEY = "CAPTURE_MOTOR_TRAVEL_REQUESTED_TURNS"
TRAVEL_REQUESTED_TOTAL_DEG_KEY = "CAPTURE_MOTOR_TRAVEL_REQUESTED_TOTAL_DEG"
PARK_TOTAL_DEG_KEY = "CAPTURE_MOTOR_PARK_TOTAL_DEG"
PARK_TURNS_KEY = "CAPTURE_MOTOR_PARK_TURNS"
PARK_ANGLE_DEG_KEY = "CAPTURE_MOTOR_PARK_ANGLE_DEG"
ENCODER_TOLERANCE_DEG_KEY = "CAPTURE_MOTOR_ENCODER_TOLERANCE_DEG"

DEFAULT_ENCODER_TOLERANCE_DEG = 5.0


@dataclass(frozen=True)
class MotorCalibrationState:
    home_raw_angle: int
    home_set_at: str
    requested_turns: float
    requested_total_deg: float
    park_total_deg: float
    park_turns: int
    park_angle_deg: float

    @property
    def park_target_deg(self) -> float:
        return abs(float(self.park_total_deg))

    def home_set_at_datetime(self) -> dt.datetime | None:
        try:
            parsed = dt.datetime.fromisoformat(self.home_set_at)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=dt.timezone.utc)
        return parsed


def turns_to_total_degrees(turns: float) -> float:
    return float(turns) * 360.0


def total_degrees_to_turns(total_degrees: float) -> int:
    return math.trunc(float(total_degrees) / 360.0)


def total_degrees_to_mod_angle(total_degrees: float) -> float:
    return float(total_degrees) % 360.0


def raw_angle_to_degrees(raw_angle: int) -> float:
    return float(raw_angle) * 360.0 / AS5600_MAX_VALUE


def build_motor_calibration_params(
    *,
    home_raw_angle: int,
    requested_turns: float,
    park_total_deg: float,
    home_set_at: str | None = None,
) -> dict[str, float | int | str]:
    requested_turns = float(requested_turns)
    park_total_deg = float(park_total_deg)
    if home_set_at is None:
        home_set_at = dt.datetime.now(dt.timezone.utc).isoformat()
    return {
        HOME_RAW_ANGLE_KEY: int(home_raw_angle),
        HOME_SET_AT_KEY: str(home_set_at),
        TRAVEL_REQUESTED_TURNS_KEY: requested_turns,
        TRAVEL_REQUESTED_TOTAL_DEG_KEY: turns_to_total_degrees(requested_turns),
        PARK_TOTAL_DEG_KEY: park_total_deg,
        PARK_TURNS_KEY: total_degrees_to_turns(park_total_deg),
        PARK_ANGLE_DEG_KEY: total_degrees_to_mod_angle(park_total_deg),
    }


def save_motor_calibration(
    *,
    home_raw_angle: int,
    requested_turns: float,
    park_total_deg: float,
    home_set_at: str | None = None,
) -> dict[str, object]:
    return set_runtime_params(
        build_motor_calibration_params(
            home_raw_angle=home_raw_angle,
            requested_turns=requested_turns,
            park_total_deg=park_total_deg,
            home_set_at=home_set_at,
        ),
        touch_updated_at=False,
    )


def load_motor_calibration() -> MotorCalibrationState | None:
    home_raw_angle = get_runtime_int(HOME_RAW_ANGLE_KEY)
    home_set_at = get_runtime_str(HOME_SET_AT_KEY)
    requested_turns = get_runtime_float(TRAVEL_REQUESTED_TURNS_KEY)
    requested_total_deg = get_runtime_float(TRAVEL_REQUESTED_TOTAL_DEG_KEY)
    park_total_deg = get_runtime_float(PARK_TOTAL_DEG_KEY)
    park_turns = get_runtime_int(PARK_TURNS_KEY)
    park_angle_deg = get_runtime_float(PARK_ANGLE_DEG_KEY)

    if home_raw_angle is None or home_set_at is None or requested_turns is None or park_total_deg is None:
        return None
    if not (0 <= int(home_raw_angle) < AS5600_MAX_VALUE):
        return None
    if not home_set_at.strip():
        return None
    if not math.isfinite(float(requested_turns)) or float(requested_turns) < 0.0:
        return None
    if not math.isfinite(float(park_total_deg)):
        return None

    if requested_total_deg is None:
        requested_total_deg = turns_to_total_degrees(requested_turns)
    if park_turns is None:
        park_turns = total_degrees_to_turns(park_total_deg)
    if park_angle_deg is None:
        park_angle_deg = total_degrees_to_mod_angle(park_total_deg)

    return MotorCalibraa tionState(
        home_raw_angle=int(home_raw_angle),
        home_set_at=str(home_set_at),
        requested_turns=float(requested_turns),
        requested_total_deg=float(requested_total_deg),
        park_total_deg=float(park_total_deg),
        park_turns=int(park_turns),
        park_angle_deg=float(park_angle_deg),
    )
def encoder_tolerance_deg() -> float:
    value = get_runtime_float(ENCODER_TOLERANCE_DEG_KEY)
    if value is None or not math.isfinite(float(value)) or float(value) < 0.0:
        return DEFAULT_ENCODER_TOLERANCE_DEG
    return float(value)
