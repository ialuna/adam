from __future__ import annotations

from dataclasses import dataclass

SMBus = None
SMBUS_IMPORT_ERROR = None

try:
    from smbus2 import SMBus as _SMBus
except Exception as smbus2_exc:  # pragma: no cover - hardware dependency
    try:
        from smbus import SMBus as _SMBus
    except Exception as smbus_exc:  # pragma: no cover - hardware dependency
        SMBUS_IMPORT_ERROR = f"smbus2: {smbus2_exc}; smbus: {smbus_exc}"
    else:
        SMBus = _SMBus
else:
    SMBus = _SMBus
    SMBUS_IMPORT_ERROR = None

AS5600_DEFAULT_ADDRESS = 0x36
AS5600_ANGLE_HIGH_REGISTER = 0x0E
AS5600_ANGLE_LOW_REGISTER = 0x0F
AS5600_MAX_VALUE = 4096
AS5600_WRAP_THRESHOLD = AS5600_MAX_VALUE // 2


@dataclass(frozen=True)
class EncoderReading:
    raw_angle: int
    angle_deg: float
    turn_count: int
    total_angle: float


class AS5600Encoder:
    """Lector incremental del encoder magnetico AS5600."""

    def __init__(
        self,
        *,
        bus_number: int = 1,
        address: int = AS5600_DEFAULT_ADDRESS,
        bus=None,
        zero_on_start: bool = True,
    ) -> None:
        self.bus_number = int(bus_number)
        self.address = int(address)
        self.zero_on_start = bool(zero_on_start)
        self._owns_bus = bus is None
        if bus is None:
            if SMBus is None:
                raise RuntimeError(f"No se pudo importar smbus2 ni smbus: {SMBUS_IMPORT_ERROR}")
            bus = SMBus(self.bus_number)
        self._bus = bus
        self._previous_angle: int | None = None
        self._position_raw = 0

    @staticmethod
    def _normalize_delta(raw_delta: int) -> int:
        if raw_delta > AS5600_WRAP_THRESHOLD:
            return raw_delta - AS5600_MAX_VALUE
        if raw_delta < -AS5600_WRAP_THRESHOLD:
            return raw_delta + AS5600_MAX_VALUE
        return raw_delta

    @staticmethod
    def _turns_from_relative_raw(relative_raw: int) -> int:
        if relative_raw >= 0:
            return relative_raw // AS5600_MAX_VALUE
        return -((-relative_raw) // AS5600_MAX_VALUE)

    @property
    def turn_count(self) -> int:
        return self._turns_from_relative_raw(self._position_raw)

    def read_raw_angle(self) -> int:
        high = self._bus.read_byte_data(self.address, AS5600_ANGLE_HIGH_REGISTER)
        low = self._bus.read_byte_data(self.address, AS5600_ANGLE_LOW_REGISTER)
        return ((high << 8) | low) & 0x0FFF

    @staticmethod
    def raw_to_degrees(raw_value: int) -> float:
        return float(raw_value) * 360.0 / AS5600_MAX_VALUE

    def reset_reference(self, *, raw_angle: int | None = None) -> EncoderReading:
        if raw_angle is None:
            raw_angle = self.read_raw_angle()
        self._previous_angle = int(raw_angle)
        self._position_raw = 0
        return EncoderReading(
            raw_angle=self._previous_angle,
            angle_deg=0.0,
            turn_count=0,
            total_angle=0.0,
        )

    def read(self) -> EncoderReading:
        raw_angle = self.read_raw_angle()

        if self._previous_angle is None:
            self._position_raw = 0 if self.zero_on_start else raw_angle
        else:
            self._position_raw += self._normalize_delta(raw_angle - self._previous_angle)

        self._previous_angle = raw_angle
        relative_raw_angle = self._position_raw % AS5600_MAX_VALUE
        angle_deg = self.raw_to_degrees(relative_raw_angle)
        total_angle = self.raw_to_degrees(self._position_raw)
        return EncoderReading(
            raw_angle=raw_angle,
            angle_deg=angle_deg,
            turn_count=self.turn_count,
            total_angle=total_angle,
        )

    def close(self) -> None:
        if not self._owns_bus or self._bus is None:
            return
        try:
            self._bus.close()
        except Exception:
            pass
        finally:
            self._bus = None
