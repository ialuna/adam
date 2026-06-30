from __future__ import annotations

import unittest

from adam.sensors.as5600 import (
    AS5600Encoder,
    AS5600_ANGLE_HIGH_REGISTER,
    AS5600_ANGLE_LOW_REGISTER,
)


class _FakeBus:
    def __init__(self, raw_values: list[int]) -> None:
        self._raw_values = list(raw_values)
        self._active_raw: int | None = None

    def read_byte_data(self, address: int, register: int) -> int:
        if register == AS5600_ANGLE_HIGH_REGISTER:
            if not self._raw_values:
                raise AssertionError("No quedan valores simulados para leer.")
            self._active_raw = self._raw_values.pop(0)
            return (self._active_raw >> 8) & 0xFF
        if register == AS5600_ANGLE_LOW_REGISTER:
            if self._active_raw is None:
                raise AssertionError("El registro bajo fue leido antes del alto.")
            raw_value = self._active_raw
            self._active_raw = None
            return raw_value & 0xFF
        raise AssertionError(f"Registro inesperado: {register}")


class AS5600EncoderTests(unittest.TestCase):
    def test_read_uses_first_sample_as_zero_reference(self) -> None:
        encoder = AS5600Encoder(bus=_FakeBus([1000, 900]))

        first = encoder.read()
        second = encoder.read()

        self.assertEqual(first.turn_count, 0)
        self.assertAlmostEqual(first.angle_deg, 0.0, places=3)
        self.assertAlmostEqual(first.total_angle, 0.0, places=3)
        self.assertEqual(second.turn_count, 0)
        self.assertGreater(second.angle_deg, 350.0)
        self.assertLess(second.total_angle, 0.0)

    def test_read_tracks_forward_wraparound_without_counting_turn_before_reference_turn(self) -> None:
        encoder = AS5600Encoder(bus=_FakeBus([4090, 10, 30]))

        first = encoder.read()
        second = encoder.read()
        third = encoder.read()

        self.assertEqual(first.turn_count, 0)
        self.assertAlmostEqual(first.angle_deg, 0.0, places=3)
        self.assertAlmostEqual(first.total_angle, 0.0, places=3)
        self.assertEqual(second.turn_count, 0)
        self.assertAlmostEqual(second.angle_deg, 16 * 360.0 / 4096, places=3)
        self.assertAlmostEqual(second.total_angle, second.angle_deg, places=3)
        self.assertEqual(third.turn_count, 0)
        self.assertAlmostEqual(third.angle_deg, 36 * 360.0 / 4096, places=3)
        self.assertAlmostEqual(third.total_angle, third.angle_deg, places=3)

    def test_read_counts_completed_forward_turns_from_reference(self) -> None:
        encoder = AS5600Encoder(bus=_FakeBus([1000, 3000, 904, 2904]))

        first = encoder.read()
        second = encoder.read()
        third = encoder.read()
        fourth = encoder.read()

        self.assertAlmostEqual(first.total_angle, 0.0, places=3)
        self.assertEqual(second.turn_count, 0)
        self.assertEqual(third.turn_count, 0)
        self.assertGreater(third.total_angle, 350.0)
        self.assertLess(third.total_angle, 360.0)
        self.assertEqual(fourth.turn_count, 1)
        self.assertGreater(fourth.total_angle, 500.0)

    def test_read_tracks_backward_wraparound_without_counting_turn_before_reference_turn(self) -> None:
        encoder = AS5600Encoder(bus=_FakeBus([10, 4090]))

        first = encoder.read()
        second = encoder.read()

        self.assertAlmostEqual(first.angle_deg, 0.0, places=3)
        self.assertAlmostEqual(first.total_angle, 0.0, places=3)
        self.assertEqual(second.turn_count, 0)
        self.assertAlmostEqual(second.angle_deg, 4080 * 360.0 / 4096, places=3)
        self.assertAlmostEqual(second.total_angle, -16 * 360.0 / 4096, places=3)

    def test_read_counts_completed_backward_turns_from_reference(self) -> None:
        encoder = AS5600Encoder(bus=_FakeBus([3000, 1000, 3096, 1096]))

        encoder.read()
        second = encoder.read()
        third = encoder.read()
        fourth = encoder.read()

        self.assertEqual(second.turn_count, 0)
        self.assertEqual(third.turn_count, 0)
        self.assertGreater(third.angle_deg, 0.0)
        self.assertLess(third.angle_deg, 10.0)
        self.assertEqual(fourth.turn_count, -1)
        self.assertLess(fourth.total_angle, -500.0)

    def test_reset_reference_uses_current_raw_as_new_zero(self) -> None:
        encoder = AS5600Encoder(bus=_FakeBus([1000, 1300, 1500]))

        encoder.read()
        encoder.read()
        zeroed = encoder.reset_reference(raw_angle=1300)
        next_read = encoder.read()

        self.assertEqual(zeroed.raw_angle, 1300)
        self.assertAlmostEqual(zeroed.total_angle, 0.0, places=3)
        self.assertAlmostEqual(next_read.total_angle, 200 * 360.0 / 4096, places=3)


if __name__ == "__main__":
    unittest.main()
