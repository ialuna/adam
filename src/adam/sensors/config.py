from __future__ import annotations

from copy import deepcopy
from typing import Any

from adam.config_loader import load_yaml_config, merge_nested_dict

DEFAULT_SENSOR_CONFIG: dict[str, Any] = {
    "ads1115": {
        "address": None,
        "addresses": ["0x48", "0x49", "0x4A", "0x4B"],
        "gain": 1,
        "sample_delay_sec": 0.01,
    },
    "voltage": {
        "channel": 0,
        "scale_factor": 8.0,
        "samples": 5,
    },
    "current": {
        "channel": 1,
        "model": 30,
        "vcc": 3.3,
        "samples": 5,
        "calibration_samples": 20,
        "zero_offset": None,
        "inverted": False,
    },
}


def load_sensor_config(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    config = deepcopy(DEFAULT_SENSOR_CONFIG)
    yaml_config = load_yaml_config("sensors/sensors.yaml") or {}
    if yaml_config:
        merge_nested_dict(config, yaml_config)
    if overrides:
        merge_nested_dict(config, overrides)
    return config
