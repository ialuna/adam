from __future__ import annotations

import unittest

from adam.sensors.ads1115 import ADS1115Diagnostics
from adam.sensors.current import CurrentSensor
from adam.sensors.service import ElectrolysisSensorSuite
from adam.sensors.voltage import VoltageSensor


class _FakeADC:
    def __init__(self, values_by_channel: dict[int, list[float]]) -> None:
        self._values_by_channel = {
            channel: list(values)
            for channel, values in values_by_channel.items()
        }
        self.connected = True
        self.address = 0x48
        self.scanned_addresses = (0x48,)
        self.last_error = None
        self.closed = False

    def read_voltage(self, channel: int, samples: int = 1) -> float | None:
        values = self._values_by_channel.get(channel, [])
        if not values:
            return None
        sample_count = max(1, int(samples))
        readings: list[float] = []
        for _ in range(sample_count):
            if not values:
                break
            readings.append(values.pop(0))
        if not readings:
            return None
        return sum(readings) / len(readings)

    def diagnostics(self) -> ADS1115Diagnostics:
        return ADS1115Diagnostics(
            connected=self.connected,
            address=self.address,
            scanned_addresses=self.scanned_addresses,
            error=self.last_error,
        )

    def close(self) -> None:
        self.closed = True


class VoltageSensorTests(unittest.TestCase):
    def test_read_real_voltage_scales_raw_value(self) -> None:
        adc = _FakeADC({0: [1.5, 1.5]})
        sensor = VoltageSensor(adc, channel=0, scale_factor=8.0, default_samples=1)

        self.assertAlmostEqual(sensor.read_raw_voltage(), 1.5, places=3)
        self.assertAlmostEqual(sensor.read_real_voltage(), 12.0, places=3)


class CurrentSensorTests(unittest.TestCase):
    def test_calibration_uses_median_and_current_conversion(self) -> None:
        adc = _FakeADC({1: [1.50, 1.55, 1.65, 1.716]})
        sensor = CurrentSensor(
            adc,
            channel=1,
            model=30,
            vcc=3.3,
            default_samples=1,
            calibration_samples=3,
        )

        zero_value = sensor.calibrate()
        current = sensor.read_current()

        self.assertAlmostEqual(zero_value or 0.0, 1.55, places=3)
        self.assertAlmostEqual(current or 0.0, (1.716 - 1.55) / 0.066, places=3)


class ElectrolysisSensorSuiteTests(unittest.TestCase):
    def test_snapshot_combines_voltage_current_and_power(self) -> None:
        adc = _FakeADC({0: [1.5], 1: [1.65]})
        suite = ElectrolysisSensorSuite(
            config={
                "voltage": {"channel": 0, "scale_factor": 8.0, "samples": 1},
                "current": {
                    "channel": 1,
                    "model": 30,
                    "samples": 1,
                    "zero_offset": 1.32,
                },
            },
            adc=adc,
        )

        snapshot = suite.read_snapshot()
        payload = snapshot.to_dict()

        self.assertTrue(snapshot.ads_connected)
        self.assertEqual(payload["ads_address"], "0x48")
        self.assertAlmostEqual(snapshot.voltage_raw or 0.0, 1.5, places=3)
        self.assertAlmostEqual(snapshot.voltage or 0.0, 12.0, places=3)
        self.assertAlmostEqual(snapshot.current_sensor_voltage or 0.0, 1.65, places=3)
        self.assertAlmostEqual(snapshot.current or 0.0, 5.0, places=3)
        self.assertAlmostEqual(snapshot.power or 0.0, 60.0, places=3)

        suite.close()
        self.assertTrue(adc.closed)


if __name__ == "__main__":
    unittest.main()
