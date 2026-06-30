from __future__ import annotations

from adam.sensors.ads1115 import ADS1115Reader


class VoltageSensor:
    """Lectura de voltaje usando un canal del ADS1115."""

    def __init__(
        self,
        adc: ADS1115Reader,
        *,
        channel: int = 0,
        scale_factor: float = 7.964,
        default_samples: int = 5,
    ) -> None:
        self.adc = adc
        self.channel = int(channel)
        self.scale_factor = float(scale_factor)
        self.default_samples = max(1, int(default_samples))

    def read_raw_voltage(self, samples: int | None = None) -> float | None:
        sample_count = self.default_samples if samples is None else max(1, int(samples))
        return self.adc.read_voltage(self.channel, samples=sample_count)

    def scale_voltage(self, raw_voltage: float) -> float:
        return float(raw_voltage) * self.scale_factor

    def read_real_voltage(self, samples: int | None = None) -> float | None:
        raw_voltage = self.read_raw_voltage(samples=samples)
        if raw_voltage is None:
            return None
        return self.scale_voltage(raw_voltage)

    def read_voltage(self, samples: int | None = None) -> float | None:
        return self.read_real_voltage(samples=samples)
