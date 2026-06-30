from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from threading import Lock
from typing import Any

from adam.sensors.ads1115 import ADS1115Reader
from adam.sensors.config import load_sensor_config
from adam.sensors.current import CurrentSensor
from adam.sensors.voltage import VoltageSensor


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return float(value)


@dataclass(frozen=True)
class SensorSnapshot:
    timestamp: dt.datetime
    ads_connected: bool
    ads_address: int | None
    voltage_raw: float | None
    voltage: float | None
    current_sensor_voltage: float | None
    current: float | None
    power: float | None
    current_zero: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp.isoformat(),
            "ads_connected": self.ads_connected,
            "ads_address": None if self.ads_address is None else hex(self.ads_address),
            "voltage_raw": self.voltage_raw,
            "voltage": self.voltage,
            "current_sensor_voltage": self.current_sensor_voltage,
            "current": self.current,
            "power": self.power,
            "current_zero": self.current_zero,
        }


class ElectrolysisSensorSuite:
    """Agrupa los lectores de voltaje y corriente para reutilizarlos juntos."""

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        adc: ADS1115Reader | None = None,
    ) -> None:
        self.config = load_sensor_config(config)

        ads_config = self.config.get("ads1115", {})
        self.adc = adc or ADS1115Reader(
            address=ads_config.get("address"),
            addresses=ads_config.get("addresses"),
            gain=int(ads_config.get("gain", 1)),
            sample_delay_sec=float(ads_config.get("sample_delay_sec", 0.01)),
        )

        voltage_config = self.config.get("voltage", {})
        self.voltage_sensor = VoltageSensor(
            self.adc,
            channel=int(voltage_config.get("channel", 0)),
            scale_factor=float(voltage_config.get("scale_factor", 8.0)),
            default_samples=int(voltage_config.get("samples", 5)),
        )

        current_config = self.config.get("current", {})
        self.current_sensor = CurrentSensor(
            self.adc,
            channel=int(current_config.get("channel", 1)),
            model=int(current_config.get("model", 30)),
            vcc=float(current_config.get("vcc", 3.3)),
            default_samples=int(current_config.get("samples", 5)),
            calibration_samples=int(current_config.get("calibration_samples", 20)),
            zero_offset=_optional_float(current_config.get("zero_offset")),
            inverted=bool(current_config.get("inverted", False)),
        )

    @property
    def connected(self) -> bool:
        return self.adc.connected

    @property
    def address(self) -> int | None:
        return self.adc.address

    @property
    def last_error(self) -> str | None:
        return self.adc.last_error

    def diagnostics(self) -> dict[str, Any]:
        ads = self.adc.diagnostics()
        return {
            "ads1115": {
                "connected": ads.connected,
                "address": None if ads.address is None else hex(ads.address),
                "scanned_addresses": [hex(address) for address in ads.scanned_addresses],
                "error": ads.error,
            },
            "voltage": {
                "channel": self.voltage_sensor.channel,
                "scale_factor": self.voltage_sensor.scale_factor,
                "samples": self.voltage_sensor.default_samples,
            },
            "current": {
                "channel": self.current_sensor.channel,
                "model": self.current_sensor.model,
                "samples": self.current_sensor.default_samples,
                "calibration_samples": self.current_sensor.calibration_samples,
                "zero_value": self.current_sensor.zero_value,
                "calibrated": self.current_sensor.calibrated,
            },
        }

    def calibrate_current(self, samples: int | None = None) -> float | None:
        return self.current_sensor.calibrate(samples=samples)

    def read_snapshot(
        self,
        *,
        voltage_samples: int | None = None,
        current_samples: int | None = None,
    ) -> SensorSnapshot:
        voltage_raw = self.voltage_sensor.read_raw_voltage(samples=voltage_samples)
        current_sensor_voltage = self.current_sensor.read_sensor_voltage(
            samples=current_samples
        )

        voltage = (
            None
            if voltage_raw is None
            else self.voltage_sensor.scale_voltage(voltage_raw)
        )
        current = (
            None
            if current_sensor_voltage is None
            else self.current_sensor.current_from_voltage(current_sensor_voltage)
        )
        power = (
            None
            if voltage is None or current is None
            else voltage * current
        )

        return SensorSnapshot(
            timestamp=dt.datetime.now(dt.timezone.utc),
            ads_connected=self.connected,
            ads_address=self.address,
            voltage_raw=voltage_raw,
            voltage=voltage,
            current_sensor_voltage=current_sensor_voltage,
            current=current,
            power=power,
            current_zero=self.current_sensor.zero_value,
        )

    def close(self) -> None:
        self.adc.close()


ElectrolisisSensorSuite = ElectrolysisSensorSuite

_sensor_suite: ElectrolysisSensorSuite | None = None
_sensor_suite_lock = Lock()


def get_sensor_suite(*, refresh: bool = False) -> ElectrolysisSensorSuite:
    global _sensor_suite
    with _sensor_suite_lock:
        if refresh and _sensor_suite is not None:
            _sensor_suite.close()
            _sensor_suite = None
        if _sensor_suite is None:
            _sensor_suite = ElectrolysisSensorSuite()
        return _sensor_suite


def reset_sensor_suite() -> None:
    global _sensor_suite
    with _sensor_suite_lock:
        if _sensor_suite is not None:
            _sensor_suite.close()
            _sensor_suite = None
