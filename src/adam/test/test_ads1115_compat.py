from __future__ import annotations

import unittest

import adafruit_ads1x15.ads1115 as ADS

from adam.sensors.ads1115 import _resolve_ads_pin


class ADS1115CompatTests(unittest.TestCase):
    def test_resolve_pin_supports_current_adafruit_api(self) -> None:
        self.assertEqual(_resolve_ads_pin(ADS, 0), 0)
        self.assertEqual(_resolve_ads_pin(ADS, 1), 1)


if __name__ == "__main__":
    unittest.main()
