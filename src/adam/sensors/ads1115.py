from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Iterable

logger = logging.getLogger(__name__)

DEFAULT_I2C_ADDRESSES = (0x48, 0x49, 0x4A, 0x4B)


def _normalize_i2c_address(value: int | str | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, int):
        return value
    raw = str(value).strip()
    if not raw:
        return None
    base = 16 if raw.lower().startswith("0x") else 10
    return int(raw, base)


def _normalize_i2c_addresses(values: Iterable[int | str] | None) -> tuple[int, ...]:
    if not values:
        return DEFAULT_I2C_ADDRESSES
    normalized: list[int] = []
    for value in values:
        parsed = _normalize_i2c_address(value)
        if parsed is None or parsed in normalized:
            continue
        normalized.append(parsed)
    return tuple(normalized) or DEFAULT_I2C_ADDRESSES


def _format_exception(exc: Exception) -> str:
    message = str(exc).strip()
    if message:
        return f"{type(exc).__name__}: {message}"
    return type(exc).__name__


def _resolve_ads_pin(ads_module, channel: int):
    legacy_name = f"P{channel}"
    if hasattr(ads_module, legacy_name):
        return getattr(ads_module, legacy_name)

    try:
        import adafruit_ads1x15.ads1x15 as ads_base
    except Exception as exc:
        raise AttributeError(
            f"No se pudo resolver el pin A{channel} del ADS1115: {exc}"
        ) from exc

    pin_enum = getattr(getattr(ads_base, "Pin", object), f"A{channel}", None)
    if pin_enum is None:
        raise AttributeError(f"La libreria ADS1115 no expone A{channel}")
    return pin_enum


@dataclass(frozen=True)
class ADS1115Diagnostics:
    connected: bool
    address: int | None
    scanned_addresses: tuple[int, ...]
    error: str | None


class ADS1115Reader:
    """Lector compartido del ADC ADS1115."""

    def __init__(
        self,
        *,
        address: int | str | None = None,
        addresses: Iterable[int | str] | None = None,
        gain: int = 1,
        sample_delay_sec: float = 0.01,
    ) -> None:
        self.gain = int(gain)
        self.sample_delay_sec = max(0.0, float(sample_delay_sec))
        self.address = _normalize_i2c_address(address)
        self.scanned_addresses: tuple[int, ...] = ()
        self.connected = False
        self.last_error: str | None = None

        candidate_addresses = list(_normalize_i2c_addresses(addresses))
        if self.address is not None and self.address not in candidate_addresses:
            candidate_addresses.insert(0, self.address)
        elif self.address is not None:
            candidate_addresses = [self.address] + [
                addr for addr in candidate_addresses if addr != self.address
            ]
        self.address_candidates = tuple(candidate_addresses)

        self._ads = None
        self._i2c = None
        self._ADS = None
        self._AnalogIn = None
        self._channels: dict[int, object] = {}

        self._initialize()

    def _initialize(self) -> None:
        try:
            import board
            import busio
            import adafruit_ads1x15.ads1115 as ADS
            from adafruit_ads1x15.analog_in import AnalogIn
        except Exception as exc:
            self.last_error = (
                "Dependencias de hardware no disponibles para ADS1115: "
                f"{_format_exception(exc)}"
            )
            logger.warning(self.last_error)
            return

        self._ADS = ADS
        self._AnalogIn = AnalogIn

        try:
            self._i2c = busio.I2C(board.SCL, board.SDA)
        except Exception as exc:
            self.last_error = f"No se pudo inicializar el bus I2C: {_format_exception(exc)}"
            logger.warning(self.last_error)
            return

        self.scanned_addresses = self._scan_addresses(self._i2c)
        candidates = self.address_candidates
        if self.scanned_addresses:
            filtered = tuple(
                address for address in candidates if address in self.scanned_addresses
            )
            if filtered:
                candidates = filtered

        last_exception: Exception | None = None
        for address in candidates:
            try:
                ads = ADS.ADS1115(self._i2c, address=address, gain=self.gain)
                test_channel = AnalogIn(ads, _resolve_ads_pin(ADS, 0))
                _ = float(test_channel.voltage)
            except Exception as exc:
                last_exception = exc
                logger.debug(
                    "No se pudo abrir ADS1115 en %s: %s",
                    hex(address),
                    exc,
                )
                continue

            self._ads = ads
            self.address = address
            self.connected = True
            self.last_error = None
            logger.info("ADS1115 detectado en %s", hex(address))
            return

        scanned = ", ".join(hex(address) for address in self.scanned_addresses)
        if last_exception is not None:
            self.last_error = (
                "No se pudo abrir el ADS1115 en ninguna direccion candidata. "
                f"Ultimo error: {_format_exception(last_exception)}"
            )
        elif scanned:
            self.last_error = (
                "No se encontro el ADS1115 en las direcciones candidatas. "
                f"Bus I2C detectado: {scanned}"
            )
        else:
            self.last_error = (
                "No se encontro el ADS1115 y no fue posible detectar direcciones I2C."
            )
        logger.warning(self.last_error)

    def _scan_addresses(self, i2c) -> tuple[int, ...]:
        try:
            if not hasattr(i2c, "try_lock") or not i2c.try_lock():
                return ()
            try:
                return tuple(i2c.scan())
            finally:
                i2c.unlock()
        except Exception as exc:
            logger.debug("No se pudo escanear el bus I2C: %s", exc)
            return ()

    def _get_channel(self, channel: int):
        if channel not in (0, 1, 2, 3):
            raise ValueError(f"Canal ADS1115 invalido: A{channel}")
        if not self.connected or self._ads is None or self._ADS is None or self._AnalogIn is None:
            return None
        if channel not in self._channels:
            pin = _resolve_ads_pin(self._ADS, channel)
            self._channels[channel] = self._AnalogIn(self._ads, pin)
        return self._channels[channel]

    def read_voltage(self, channel: int, samples: int = 1) -> float | None:
        if not self.connected:
            return None
        sample_count = max(1, int(samples))
        try:
            analog_input = self._get_channel(channel)
            if analog_input is None:
                return None
            readings: list[float] = []
            for index in range(sample_count):
                readings.append(float(analog_input.voltage))
                if index + 1 < sample_count and self.sample_delay_sec > 0:
                    time.sleep(self.sample_delay_sec)
            return sum(readings) / len(readings)
        except Exception as exc:
            self.last_error = f"Error leyendo ADS1115 en A{channel}: {exc}"
            logger.error(self.last_error)
            return None

    def diagnostics(self) -> ADS1115Diagnostics:
        return ADS1115Diagnostics(
            connected=self.connected,
            address=self.address,
            scanned_addresses=self.scanned_addresses,
            error=self.last_error,
        )

    def close(self) -> None:
        self._channels.clear()
        if self._i2c is not None and hasattr(self._i2c, "deinit"):
            try:
                self._i2c.deinit()
            except Exception:
                pass
        self._i2c = None
        self._ads = None
        self.connected = False
