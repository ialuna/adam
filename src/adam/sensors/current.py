from __future__ import annotations

import logging
import statistics

from adam.sensors.ads1115 import ADS1115Reader

logger = logging.getLogger(__name__)


class CurrentSensor:
    """Lectura de corriente usando ACS712 conectado al ADS1115."""

    SENSITIVITIES = {
        5: 0.185,
        20: 0.100,
        30: 0.066,
    }

    def __init__(
        self,
        adc: ADS1115Reader,
        *,
        channel: int = 1,
        model: int = 30,
        vcc: float = 3.3,
        default_samples: int = 5,
        calibration_samples: int = 20,
        zero_offset: float | None = None,
        inverted: bool = False,
    ) -> None:
        if model not in self.SENSITIVITIES:
            raise ValueError(f"Modelo ACS712 no soportado: {model}")

        self.adc = adc
        self.channel = int(channel)
        self.model = int(model)
        self.vcc = float(vcc)
        self.default_samples = max(1, int(default_samples))
        self.calibration_samples = max(1, int(calibration_samples))
        self.sensitivity = self.SENSITIVITIES[self.model]
        self.inverted = bool(inverted)

        self._zero_value = (
            float(zero_offset) if zero_offset is not None else self.vcc / 2.0
        )
        self._calibrated = zero_offset is not None

    @property
    def calibrated(self) -> bool:
        return self._calibrated

    @property
    def zero_value(self) -> float:
        return self._zero_value

    def calibrate(self, samples: int | None = None) -> float | None:
        if not self.adc.connected:
            logger.warning("No se puede calibrar corriente sin ADS1115 conectado")
            return None

        sample_count = (
            self.calibration_samples if samples is None else max(1, int(samples))
        )
        readings: list[float] = []
        for _ in range(sample_count):
            voltage = self.adc.read_voltage(self.channel, samples=1)
            if voltage is not None:
                readings.append(voltage)

        if not readings:
            logger.error("No se obtuvieron lecturas validas para calibrar el ACS712")
            return None

        self._zero_value = float(statistics.median(readings))
        self._calibrated = True
        logger.info("ACS712 calibrado. Punto cero: %.4f V", self._zero_value)
        return self._zero_value

    def read_sensor_voltage(self, samples: int | None = None) -> float | None:
        sample_count = self.default_samples if samples is None else max(1, int(samples))
        return self.adc.read_voltage(self.channel, samples=sample_count)

    def current_from_voltage(self, voltage: float) -> float:
        current = (float(voltage) - self._zero_value) / self.sensitivity
        if self.inverted:
            current = -current
        return current

    def read_current(self, samples: int | None = None) -> float | None:
        voltage = self.read_sensor_voltage(samples=samples)
        if voltage is None:
            return None
        return self.current_from_voltage(voltage)
