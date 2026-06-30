"""Send image capture metadata (and optionally image bytes) over XBee.

This module implements the protocol described in `docs/rfc-xbee-image-transfer.md`.
Messages are sent in "transparent mode" as JSON lines with an envelope:
  {"mac": "...", "ts": <ms>, "type": "...", "data": {...}}

Image payload (thumbnail/full) is transferred using:
  image_start -> image_chunk* -> image_end

For each image_chunk, the header is a JSON line and the raw bytes are written
after the newline (exactly `len` bytes). An optional delay between the header
and bytes can be configured via environment settings.
"""

from __future__ import annotations

import glob
import hashlib
import io
import json
import logging
import math
import os
import re
import time
import uuid
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

import cv2
import serial

from adam.xbee.config import resolve_xbee_enabled, resolve_xbee_image_mode

logger = logging.getLogger(__name__)

_MAC_HEX_12_RE = re.compile(r"^[0-9a-fA-F]{12}$")
_SUPPORTED_TS_MODES = {"boot", "epoch"}
_SUPPORTED_IMAGE_MODES = {"none", "thumbnail", "full"}
_SUPPORTED_IMAGE_FORMATS = {"jpeg", "avif"}
_CHUNK_CHECKSUM_ALG = "crc32"
_RESTARTABLE_IMAGE_RECEIPT_REASONS = {"sha256_mismatch", "bytes_incomplete"}


def normalize_image_format(value: str | None) -> str:
    raw = (value or "").strip().lower()
    if raw in {"jpeg", "jpg"}:
        return "jpeg"
    if raw in {"avif"}:
        return "avif"
    return "jpeg"


def _truthy(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _coerce_int(value: str | None, default: int) -> int:
    if value is None or value.strip() == "":
        return int(default)
    try:
        return int(value, 10)
    except ValueError:
        return int(default)


def _coerce_float(value: str | None, default: float) -> float:
    if value is None or value.strip() == "":
        return float(default)
    try:
        return float(value)
    except ValueError:
        return float(default)


def normalize_mac(value: str | None) -> str | None:
    """Normalize MAC to AA:BB:CC:DD:EE:FF when possible."""
    if value is None:
        return None
    value = str(value).strip()
    if value == "":
        return None

    hex_only = re.sub(r"[^0-9a-fA-F]", "", value)
    if len(hex_only) == 12 and _MAC_HEX_12_RE.match(hex_only):
        hex_only = hex_only.upper()
        return ":".join(hex_only[i : i + 2] for i in range(0, 12, 2))

    return value


def _read_sysfs_mac(iface: str) -> str | None:
    path = Path("/sys/class/net") / iface / "address"
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    mac = normalize_mac(raw)
    if not mac or mac.upper() == "00:00:00:00:00:00":
        return None
    return mac


def detect_host_mac() -> str | None:
    """Detect a stable MAC for this host."""
    preferred = (os.getenv("ARU_MAC_IFACE", "") or "").strip()
    if preferred:
        mac = _read_sysfs_mac(preferred)
        if mac:
            return mac

    for iface in ("eth0", "wlan0", "en0"):
        mac = _read_sysfs_mac(iface)
        if mac:
            return mac

    try:
        net_root = Path("/sys/class/net")
        if net_root.exists():
            for iface_path in sorted(net_root.iterdir()):
                iface = iface_path.name
                if iface == "lo":
                    continue
                mac = _read_sysfs_mac(iface)
                if mac:
                    return mac
    except OSError:
        pass

    try:
        node = uuid.getnode()
        # uuid.getnode() uses a random MAC if it cannot read it; in that case it sets multicast bit.
        if (node >> 40) % 2 == 0:
            mac = ":".join(f"{(node >> (8 * i)) & 0xFF:02X}" for i in reversed(range(6)))
            return normalize_mac(mac)
    except Exception:
        pass

    return None


def _serial_candidates(port_spec: str) -> list[str]:
    spec = (port_spec or "").strip()
    if spec.lower() in {"", "auto"}:
        patterns = [
            "/dev/serial/by-id/*",
            "/dev/serial0",
            "/dev/serial1",
            "/dev/ttyAMA*",
            "/dev/ttyS*",
            "/dev/ttyUSB*",
            "/dev/ttyACM*",
        ]
    elif any(ch in spec for ch in "*?[]"):
        patterns = [spec]
    else:
        return [spec]

    candidates: list[str] = []
    for pattern in patterns:
        candidates.extend(sorted(glob.glob(pattern)))

    try:
        from serial.tools import list_ports

        candidates.extend(port.device for port in list_ports.comports())
    except Exception:
        pass

    seen: set[str] = set()
    unique: list[str] = []
    for candidate in candidates:
        if candidate and candidate not in seen:
            seen.add(candidate)
            unique.append(candidate)
    return unique


def _ack_matches(line: str) -> bool:
    cleaned = (line or "").strip()
    if not cleaned:
        return False
    if cleaned.upper() == "ACK":
        return True
    parsed = _extract_json_dict(cleaned)
    if not isinstance(parsed, dict):
        return False
    ack_value = parsed.get("ack")
    if ack_value not in (1, True, "1"):
        return False
    kind = str(parsed.get("kind") or "").strip().lower()
    return kind != "image_end"


@dataclass(frozen=True, slots=True)
class XBeeSettings:
    enabled: bool
    port: str
    baud: int
    parity_name: str
    timeout: float
    write_timeout: float
    rtscts: bool
    ts_mode: str
    device_mac: str | None
    project: str
    image_mode: str
    image_format: str
    thumb_max_side: int
    thumb_quality: int
    full_quality: int
    avif_speed: int
    chunk_size: int
    wait_ack: bool
    ack_timeout: float
    require_ack: bool
    chunk_interval: float
    header_bytes_delay: float
    log_tx: bool
    log_image_chunks: bool

    @classmethod
    def from_env(cls) -> "XBeeSettings":
        enabled, _ = resolve_xbee_enabled()
        port = (os.getenv("ARU_SERIAL_PORT", "auto") or "auto").strip()
        baud = _coerce_int(os.getenv("ARU_SERIAL_BAUD", "9600"), 9600)
        parity_name = (os.getenv("ARU_SERIAL_PARITY", "none") or "none").strip().lower()
        timeout = _coerce_float(os.getenv("ARU_SERIAL_TIMEOUT", "1"), 1.0)
        write_timeout = max(0.1, _coerce_float(os.getenv("ARU_SERIAL_WRITE_TIMEOUT", "5"), 5.0))
        rtscts = _truthy(os.getenv("ARU_SERIAL_RTSCTS", "0"))
        ts_mode = (os.getenv("ARU_TS_MODE", "boot") or "boot").strip().lower()
        if ts_mode not in _SUPPORTED_TS_MODES:
            ts_mode = "boot"

        device_mac = (os.getenv("ARU_DEVICE_MAC") or os.getenv("ARU_MAC") or "").strip() or None
        if device_mac and device_mac.lower() == "auto":
            device_mac = None

        project = (os.getenv("ARU_XBEE_PROJECT") or os.getenv("ARU_PROJECT") or "adam").strip() or "adam"

        image_mode, _ = resolve_xbee_image_mode()

        image_format = normalize_image_format(os.getenv("ARU_XBEE_IMAGE_FORMAT", "jpeg"))
        if image_format not in _SUPPORTED_IMAGE_FORMATS:
            image_format = "jpeg"

        thumb_max_side = max(1, _coerce_int(os.getenv("ARU_XBEE_THUMB_MAX_SIDE", "320"), 320))
        thumb_quality = _coerce_int(os.getenv("ARU_XBEE_THUMB_QUALITY", "60"), 60)
        thumb_quality = max(1, min(100, thumb_quality))

        full_quality = _coerce_int(os.getenv("ARU_XBEE_FULL_QUALITY"), thumb_quality)
        full_quality = max(1, min(100, full_quality))

        avif_speed = _coerce_int(os.getenv("ARU_XBEE_AVIF_SPEED", "6"), 6)
        avif_speed = max(0, min(10, avif_speed))

        chunk_size = max(1, _coerce_int(os.getenv("ARU_XBEE_CHUNK_SIZE", "1024"), 1024))
        wait_ack = _truthy(os.getenv("ARU_XBEE_WAIT_ACK", "0"))
        ack_timeout = max(0.1, _coerce_float(os.getenv("ARU_XBEE_ACK_TIMEOUT", "5"), 5.0))
        require_ack = _truthy(os.getenv("ARU_XBEE_REQUIRE_ACK", "0"))
        chunk_interval = max(0.0, _coerce_float(os.getenv("ARU_XBEE_CHUNK_INTERVAL", "0.05"), 0.05))
        header_bytes_delay = max(
            0.0,
            _coerce_float(os.getenv("ARU_XBEE_HEADER_BYTES_DELAY", "0"), 0.0),
        )

        log_tx = _truthy(os.getenv("ARU_XBEE_LOG_TX", "1"))
        log_image_chunks = _truthy(os.getenv("ARU_XBEE_LOG_IMAGE_CHUNKS", "0"))

        return cls(
            enabled=enabled,
            port=port,
            baud=baud,
            parity_name=parity_name,
            timeout=timeout,
            write_timeout=write_timeout,
            rtscts=rtscts,
            ts_mode=ts_mode,
            device_mac=normalize_mac(device_mac) or device_mac,
            project=project,
            image_mode=image_mode,
            image_format=image_format,
            thumb_max_side=thumb_max_side,
            thumb_quality=thumb_quality,
            full_quality=full_quality,
            avif_speed=avif_speed,
            chunk_size=chunk_size,
            wait_ack=wait_ack,
            ack_timeout=ack_timeout,
            require_ack=require_ack,
            chunk_interval=chunk_interval,
            header_bytes_delay=header_bytes_delay,
            log_tx=log_tx,
            log_image_chunks=log_image_chunks,
        )


@dataclass(frozen=True, slots=True)
class ImageReceipt:
    capture_id: str
    variant: str | None
    image_ok: bool | None
    reason: str | None
    received_bytes: int | None
    expected_bytes: int | None
    sha256: str | None
    expected_sha256: str | None
    attempt: int | None
    max_attempts: int | None
    missing_chunks: tuple[int, ...] = field(default_factory=tuple)
    corrupt_chunks: tuple[int, ...] = field(default_factory=tuple)


def _parse_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_bool(value: Any) -> bool | None:
    if value in (1, True, "1", "true", "True"):
        return True
    if value in (0, False, "0", "false", "False"):
        return False
    return None


def _parse_chunk_indices(value: Any) -> tuple[int, ...]:
    if value is None or isinstance(value, (str, bytes, bytearray)):
        return ()
    try:
        iterator = iter(value)
    except TypeError:
        return ()

    indices: list[int] = []
    seen: set[int] = set()
    for item in iterator:
        idx = _parse_int(item)
        if idx is None or idx < 0 or idx in seen:
            continue
        seen.add(idx)
        indices.append(idx)
    return tuple(indices)


def _merge_chunk_indices(*groups: Iterable[int]) -> tuple[int, ...]:
    merged: list[int] = []
    seen: set[int] = set()
    for group in groups:
        for idx in group:
            if idx in seen:
                continue
            seen.add(idx)
            merged.append(idx)
    return tuple(merged)


def _chunk_crc32_hex(payload: bytes) -> str:
    return f"{zlib.crc32(payload) & 0xFFFFFFFF:08X}"


def _extract_json_dict(line: str) -> dict | None:
    """Try to extract a JSON object even if the line has leading noise (e.g. 'ACK{...}')."""
    cleaned = (line or "").strip()
    if not cleaned:
        return None
    start = cleaned.find("{")
    if start < 0:
        return None
    try:
        parsed, _end = json.JSONDecoder().raw_decode(cleaned[start:])
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def _parse_image_end_receipt(
    line: str,
    *,
    capture_id: str | None,
    variant: str | None = None,
    attempt: int | None = None,
) -> ImageReceipt | None:
    parsed = _extract_json_dict(line)
    if parsed is None:
        return None
    kind = str(parsed.get("kind") or "").strip().lower()
    if kind != "image_end":
        return None
    parsed_capture_id = str(parsed.get("capture_id") or "").strip()
    if capture_id is not None and parsed_capture_id != str(capture_id):
        return None
    parsed_variant = str(parsed.get("variant") or "").strip() or None
    if variant is not None and parsed_variant != variant:
        return None
    parsed_attempt = _parse_int(parsed.get("attempt"))
    if attempt is not None and parsed_attempt is not None and parsed_attempt != attempt:
        return None

    return ImageReceipt(
        capture_id=parsed_capture_id,
        variant=parsed_variant,
        image_ok=_parse_bool(parsed.get("image_ok")),
        reason=str(parsed.get("reason") or "").strip() or None,
        received_bytes=_parse_int(parsed.get("received_bytes")),
        expected_bytes=_parse_int(parsed.get("expected_bytes")),
        sha256=str(parsed.get("sha256") or "").strip() or None,
        expected_sha256=str(parsed.get("expected_sha256") or "").strip() or None,
        attempt=parsed_attempt,
        max_attempts=_parse_int(parsed.get("max_attempts")),
        missing_chunks=_parse_chunk_indices(parsed.get("missing_chunks")),
        corrupt_chunks=_parse_chunk_indices(parsed.get("corrupt_chunks")),
    )


def _image_msg_id(*, capture_id: str, variant: str, kind: str, idx: int | None = None) -> str:
    capture_id_norm = str(capture_id).strip()
    variant_norm = str(variant or "full").strip() or "full"
    if kind == "chunk":
        return f"{capture_id_norm}:{variant_norm}:chunk:{int(idx) if idx is not None else 0}"
    return f"{capture_id_norm}:{variant_norm}:{kind}"


class XBeeSender:
    """Send JSON lines + optional binary chunks over a serial port."""

    def __init__(self, settings: XBeeSettings) -> None:
        self.settings = settings
        self.serial: serial.Serial | None = None
        self.serial_port: str | None = None
        self._start_monotonic = time.monotonic()

    @staticmethod
    def _parity_value(parity_name: str) -> str:
        name = (parity_name or "none").strip().lower()
        return {
            "none": serial.PARITY_NONE,
            "even": serial.PARITY_EVEN,
            "odd": serial.PARITY_ODD,
            "n": serial.PARITY_NONE,
            "e": serial.PARITY_EVEN,
            "o": serial.PARITY_ODD,
        }.get(name, serial.PARITY_NONE)

    def open(self) -> None:
        if self.serial and self.serial.is_open:
            return

        parity = self._parity_value(self.settings.parity_name)
        last_exc: Exception | None = None
        for port in _serial_candidates(self.settings.port) or [self.settings.port]:
            try:
                self.serial = serial.Serial(
                    port=port,
                    baudrate=int(self.settings.baud),
                    bytesize=serial.EIGHTBITS,
                    parity=parity,
                    stopbits=serial.STOPBITS_ONE,
                    timeout=float(self.settings.timeout),
                    write_timeout=float(self.settings.write_timeout),
                    rtscts=bool(self.settings.rtscts),
                )
                self.serial_port = port
                try:
                    self.serial.reset_input_buffer()
                except Exception:
                    pass
                try:
                    self.serial.reset_output_buffer()
                except Exception:
                    pass
                logger.info(
                    "XBee serial abierto: %s @ %s baud (parity=%s)",
                    port,
                    self.settings.baud,
                    self.settings.parity_name,
                )
                return
            except serial.SerialException as exc:
                last_exc = exc
                logger.warning("No se pudo abrir %s: %s", port, exc)

        msg = f"No se pudo abrir el puerto serial (ARU_SERIAL_PORT={self.settings.port!r})"
        if last_exc is not None:
            raise RuntimeError(f"{msg}. Último error: {last_exc}") from last_exc
        raise RuntimeError(msg)

    def close(self) -> None:
        if self.serial and self.serial.is_open:
            self.serial.close()
        self.serial = None
        self.serial_port = None

    def __enter__(self) -> "XBeeSender":
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:  # noqa: ANN001
        self.close()

    def _now_ts_ms(self) -> int:
        if self.settings.ts_mode == "epoch":
            return int(time.time() * 1000)
        return int((time.monotonic() - self._start_monotonic) * 1000)

    def send_line(self, line: str) -> None:
        if not self.serial or not self.serial.is_open:
            raise RuntimeError("Serial no está abierto")
        payload = line
        if not payload.endswith("\n"):
            payload += "\n"
        try:
            self.serial.write(payload.encode("utf-8"))
            self.serial.flush()
        except serial.SerialTimeoutException as exc:
            port = self.serial_port or self.settings.port
            raise RuntimeError(f"Timeout escribiendo al puerto serial {port}") from exc
        except serial.SerialException as exc:
            port = self.serial_port or self.settings.port
            raise RuntimeError(f"Error escribiendo al puerto serial {port}: {exc}") from exc

    def send_json(self, payload: dict[str, Any]) -> None:
        self.send_line(json.dumps(payload, ensure_ascii=False))

    def send_message(
        self,
        *,
        device_mac: str,
        msg_type: str,
        data: dict[str, Any],
        ts_ms: int | None = None,
        msg_id: str | int | None = None,
    ) -> dict:
        if ts_ms is None:
            ts_ms = self._now_ts_ms()
        payload_data = dict(data or {})
        if self.settings.project and "project" not in payload_data:
            payload_data["project"] = self.settings.project
        payload = {
            "id": msg_id,
            "mac": normalize_mac(device_mac) or device_mac,
            "ts": int(ts_ms),
            "type": str(msg_type),
            "data": payload_data,
        }
        if msg_id is None:
            payload.pop("id", None)
        self.send_json(payload)
        if self.settings.log_tx and (msg_type != "image_chunk" or self.settings.log_image_chunks):
            logger.info("XBee TX: %s", json.dumps(payload, ensure_ascii=False))
        return payload

    def send_bytes(self, payload: bytes) -> None:
        if not self.serial or not self.serial.is_open:
            raise RuntimeError("Serial no está abierto")
        if not payload:
            return
        try:
            self.serial.write(payload)
            self.serial.flush()
        except serial.SerialTimeoutException as exc:
            port = self.serial_port or self.settings.port
            raise RuntimeError(f"Timeout escribiendo al puerto serial {port}") from exc
        except serial.SerialException as exc:
            port = self.serial_port or self.settings.port
            raise RuntimeError(f"Error escribiendo al puerto serial {port}: {exc}") from exc

    def read_line(self, *, timeout: float) -> str | None:
        if not self.serial or not self.serial.is_open:
            return None
        previous_timeout = self.serial.timeout
        try:
            self.serial.timeout = float(timeout)
            raw = self.serial.readline()
        finally:
            self.serial.timeout = previous_timeout
        if not raw:
            return None
        return raw.decode("utf-8", errors="replace").strip()

    def _wait_ack_or_raise(self, *, timeout: float, label: str) -> None:
        if not self.settings.wait_ack:
            return
        deadline = time.monotonic() + float(timeout)
        line = None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            line = self.read_line(timeout=remaining)
            if line is None:
                continue
            if _ack_matches(line):
                return
        if self.settings.require_ack:
            raise RuntimeError(f"ACK timeout/fail ({label}). Recibido: {line!r}")

    def wait_for_ack(self, *, label: str, timeout: float | None = None) -> None:
        """Optionally wait for ACK depending on settings."""
        self._wait_ack_or_raise(timeout=float(timeout or self.settings.ack_timeout), label=label)

    def wait_for_image_end_receipt(
        self,
        *,
        capture_id: str,
        variant: str | None = None,
        attempt: int | None = None,
        timeout: float,
    ) -> ImageReceipt | None:
        deadline = time.monotonic() + float(timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            line = self.read_line(timeout=remaining)
            if not line:
                continue
            receipt = _parse_image_end_receipt(
                line,
                capture_id=capture_id,
                variant=variant,
                attempt=attempt,
            )
            if receipt is not None:
                return receipt

    def _send_image_chunk(
        self,
        *,
        device_mac: str,
        capture_id: str,
        variant: str,
        idx: int,
        chunks_total: int,
        chunk: bytes,
        meta: dict[str, Any],
    ) -> None:
        if not chunk:
            raise RuntimeError(f"Chunk vacío para capture_id={capture_id} idx={idx}")
        self.send_message(
            device_mac=device_mac,
            msg_type="image_chunk",
            msg_id=_image_msg_id(capture_id=capture_id, variant=variant, kind="chunk", idx=idx),
            data={
                "capture_id": capture_id,
                "idx": idx,
                "total": chunks_total,
                "len": len(chunk),
                "chunk_crc32": _chunk_crc32_hex(chunk),
                **meta,
            },
        )
        if self.settings.header_bytes_delay > 0:
            time.sleep(float(self.settings.header_bytes_delay))
        self.send_bytes(chunk)
        self._wait_ack_or_raise(timeout=self.settings.ack_timeout, label=f"image_chunk[{idx}]")
        if not self.settings.wait_ack and self.settings.chunk_interval > 0:
            time.sleep(float(self.settings.chunk_interval))

    def _send_image_end_and_wait(
        self,
        *,
        device_mac: str,
        capture_id: str,
        variant: str,
        payload_sha256: str,
        meta: dict[str, Any],
        receipt_timeout: float | None,
        receipt_lookup: Callable[[], ImageReceipt | None] | None,
    ) -> ImageReceipt | None:
        self.send_message(
            device_mac=device_mac,
            msg_type="image_end",
            msg_id=_image_msg_id(capture_id=capture_id, variant=variant, kind="end"),
            data={
                "capture_id": capture_id,
                "variant": variant,
                "payload_sha256": payload_sha256,
                **meta,
            },
        )
        receipt = self.wait_for_image_end_receipt(
            capture_id=capture_id,
            variant=variant,
            attempt=_parse_int(meta.get("attempt")),
            timeout=float(receipt_timeout or self.settings.ack_timeout),
        )
        if receipt is not None or receipt_lookup is None:
            return receipt
        return receipt_lookup()

    def _send_image_transfer(
        self,
        *,
        device_mac: str,
        capture_id: str,
        variant: str,
        image_format: str,
        bytes_total: int,
        chunk_size: int,
        chunks_total: int,
        payload_sha256: str,
        meta: dict[str, Any],
        start_data: dict[str, Any] | None,
        send_chunks: Callable[[Iterable[int]], None],
        receipt_timeout: float | None,
        receipt_lookup: Callable[[], ImageReceipt | None] | None = None,
    ) -> ImageReceipt | None:
        max_missing_rounds = max(1, _parse_int(meta.get("max_attempts")) or 3)
        max_full_restart_rounds = 1
        full_restart_round = 0
        transfer_started_monotonic = time.monotonic()
        logger.info(
            "XBee image stream start: capture_id=%s variant=%s bytes_total=%s chunk_size=%s chunks_total=%s "
            "attempt=%s/%s receipt_timeout=%s",
            capture_id,
            variant,
            bytes_total,
            chunk_size,
            chunks_total,
            _parse_int(meta.get("attempt")),
            _parse_int(meta.get("max_attempts")),
            float(receipt_timeout or self.settings.ack_timeout),
        )

        while True:
            self.send_message(
                device_mac=device_mac,
                msg_type="image_start",
                msg_id=_image_msg_id(capture_id=capture_id, variant=variant, kind="start"),
                data={
                    "capture_id": capture_id,
                    "variant": variant,
                    "format": image_format,
                    "encoding": "raw",
                    "bytes_total": bytes_total,
                    "chunk_size": chunk_size,
                    "chunks_total": chunks_total,
                    "payload_sha256": payload_sha256,
                    "chunk_checksum_alg": _CHUNK_CHECKSUM_ALG,
                    **(start_data or {}),
                    **meta,
                },
            )
            self._wait_ack_or_raise(timeout=self.settings.ack_timeout, label="image_start")

            if chunks_total > 0:
                send_chunks(range(chunks_total))

            receipt = self._send_image_end_and_wait(
                device_mac=device_mac,
                capture_id=capture_id,
                variant=variant,
                payload_sha256=payload_sha256,
                meta=meta,
                receipt_timeout=receipt_timeout,
                receipt_lookup=receipt_lookup,
            )
            if receipt is None:
                logger.warning(
                    "XBee image stream sin receipt: capture_id=%s variant=%s elapsed_ms=%s",
                    capture_id,
                    variant,
                    int((time.monotonic() - transfer_started_monotonic) * 1000),
                )
            else:
                logger.info(
                    "XBee image stream receipt: capture_id=%s variant=%s image_ok=%s reason=%s "
                    "received_bytes=%s expected_bytes=%s missing=%s corrupt=%s elapsed_ms=%s",
                    capture_id,
                    variant,
                    receipt.image_ok,
                    receipt.reason,
                    receipt.received_bytes,
                    receipt.expected_bytes,
                    list(receipt.missing_chunks),
                    list(receipt.corrupt_chunks),
                    int((time.monotonic() - transfer_started_monotonic) * 1000),
                )
            if receipt is None or receipt.image_ok is not False:
                return receipt

            selective_round = 0
            while receipt.image_ok is False:
                missing_chunks = tuple(
                    idx for idx in _parse_chunk_indices(receipt.missing_chunks) if idx < chunks_total
                )
                corrupt_chunks = tuple(
                    idx for idx in _parse_chunk_indices(receipt.corrupt_chunks) if idx < chunks_total
                )
                retry_chunks = _merge_chunk_indices(missing_chunks, corrupt_chunks)
                if not retry_chunks:
                    break
                if selective_round >= max_missing_rounds:
                    logger.warning(
                        "ARU sigue reportando chunks para reenvío selectivo; se agotó el límite "
                        "(capture_id=%s variant=%s rounds=%s missing=%s corrupt=%s)",
                        capture_id,
                        variant,
                        selective_round,
                        list(missing_chunks),
                        list(corrupt_chunks),
                    )
                    return receipt

                selective_round += 1
                logger.warning(
                    "ARU reportó %s chunk(s) para reenvío selectivo; reenviando solo esos índices "
                    "(capture_id=%s variant=%s round=%s/%s missing=%s corrupt=%s retry=%s)",
                    len(retry_chunks),
                    capture_id,
                    variant,
                    selective_round,
                    max_missing_rounds,
                    list(missing_chunks),
                    list(corrupt_chunks),
                    list(retry_chunks),
                )
                send_chunks(retry_chunks)
                receipt = self._send_image_end_and_wait(
                    device_mac=device_mac,
                    capture_id=capture_id,
                    variant=variant,
                    payload_sha256=payload_sha256,
                    meta=meta,
                    receipt_timeout=receipt_timeout,
                    receipt_lookup=receipt_lookup,
                )
                if receipt is None:
                    logger.warning(
                        "XBee image stream sin receipt tras reenvío selectivo: capture_id=%s variant=%s elapsed_ms=%s",
                        capture_id,
                        variant,
                        int((time.monotonic() - transfer_started_monotonic) * 1000),
                    )
                else:
                    logger.info(
                        "XBee image stream receipt tras reenvío: capture_id=%s variant=%s image_ok=%s reason=%s "
                        "received_bytes=%s expected_bytes=%s missing=%s corrupt=%s elapsed_ms=%s",
                        capture_id,
                        variant,
                        receipt.image_ok,
                        receipt.reason,
                        receipt.received_bytes,
                        receipt.expected_bytes,
                        list(receipt.missing_chunks),
                        list(receipt.corrupt_chunks),
                        int((time.monotonic() - transfer_started_monotonic) * 1000),
                    )
                if receipt is None or receipt.image_ok is not False:
                    return receipt

            if receipt is None or receipt.image_ok is not False:
                return receipt
            if receipt.reason not in _RESTARTABLE_IMAGE_RECEIPT_REASONS:
                return receipt
            if full_restart_round >= max_full_restart_rounds:
                logger.warning(
                    "ARU sigue devolviendo %s sin índices de reintento; se agotó reinicio completo "
                    "(capture_id=%s variant=%s rounds=%s)",
                    receipt.reason,
                    capture_id,
                    variant,
                    full_restart_round,
                )
                return receipt

            full_restart_round += 1
            logger.warning(
                "ARU devolvió %s sin índices de reintento; reiniciando stream completo "
                "(capture_id=%s variant=%s round=%s/%s)",
                receipt.reason,
                capture_id,
                variant,
                full_restart_round,
                max_full_restart_rounds,
            )

    def send_image_bytes(
        self,
        *,
        device_mac: str,
        capture_id: str,
        variant: str,
        payload_bytes: bytes,
        image_format: str = "jpeg",
        start_data: dict[str, Any] | None = None,
        attempt: int | None = None,
        max_attempts: int | None = None,
        receipt_timeout: float | None = None,
        receipt_lookup: Callable[[], ImageReceipt | None] | None = None,
    ) -> ImageReceipt | None:
        if not payload_bytes:
            return None
        image_format_norm = normalize_image_format(image_format)
        variant_norm = str(variant or "full").strip() or "full"
        payload_sha256 = hashlib.sha256(payload_bytes).hexdigest()
        chunk_size = int(self.settings.chunk_size)
        bytes_total = len(payload_bytes)
        chunks_total = int(math.ceil(bytes_total / chunk_size)) if bytes_total else 0
        meta: dict[str, Any] = {}
        if attempt is not None:
            meta["attempt"] = int(attempt)
        if max_attempts is not None:
            meta["max_attempts"] = int(max_attempts)

        def send_selected_chunks(indices: Iterable[int]) -> None:
            for idx in indices:
                start = idx * chunk_size
                chunk = payload_bytes[start : start + chunk_size]
                self._send_image_chunk(
                    device_mac=device_mac,
                    capture_id=capture_id,
                    variant=variant_norm,
                    idx=idx,
                    chunks_total=chunks_total,
                    chunk=chunk,
                    meta=meta,
                )

        return self._send_image_transfer(
            device_mac=device_mac,
            capture_id=capture_id,
            variant=variant_norm,
            image_format=image_format_norm,
            bytes_total=bytes_total,
            chunk_size=chunk_size,
            chunks_total=chunks_total,
            payload_sha256=payload_sha256,
            meta=meta,
            start_data=start_data,
            send_chunks=send_selected_chunks,
            receipt_timeout=receipt_timeout,
            receipt_lookup=receipt_lookup,
        )

    def send_image_file(
        self,
        *,
        device_mac: str,
        capture_id: str,
        variant: str,
        file_path: Path,
        payload_sha256: str | None = None,
        image_format: str = "jpeg",
        start_data: dict[str, Any] | None = None,
        attempt: int | None = None,
        max_attempts: int | None = None,
        receipt_timeout: float | None = None,
        receipt_lookup: Callable[[], ImageReceipt | None] | None = None,
    ) -> ImageReceipt | None:
        if not file_path.exists():
            raise FileNotFoundError(str(file_path))
        bytes_total = int(file_path.stat().st_size)
        if bytes_total <= 0:
            return None
        image_format_norm = normalize_image_format(image_format)
        variant_norm = str(variant or "full").strip() or "full"
        chunk_size = int(self.settings.chunk_size)
        chunks_total = int(math.ceil(bytes_total / chunk_size))
        if not payload_sha256:
            digest = hashlib.sha256()
            with file_path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            payload_sha256 = digest.hexdigest()

        meta: dict[str, Any] = {}
        if attempt is not None:
            meta["attempt"] = int(attempt)
        if max_attempts is not None:
            meta["max_attempts"] = int(max_attempts)

        with file_path.open("rb") as handle:
            def send_selected_chunks(indices: Iterable[int]) -> None:
                for idx in indices:
                    start = idx * chunk_size
                    handle.seek(start)
                    remaining = bytes_total - start
                    if remaining <= 0:
                        raise RuntimeError(
                            f"Chunk fuera de rango para capture_id={capture_id} idx={idx} total={chunks_total}"
                        )
                    chunk = handle.read(min(chunk_size, remaining))
                    self._send_image_chunk(
                        device_mac=device_mac,
                        capture_id=capture_id,
                        variant=variant_norm,
                        idx=idx,
                        chunks_total=chunks_total,
                        chunk=chunk,
                        meta=meta,
                    )

            return self._send_image_transfer(
                device_mac=device_mac,
                capture_id=capture_id,
                variant=variant_norm,
                image_format=image_format_norm,
                bytes_total=bytes_total,
                chunk_size=chunk_size,
                chunks_total=chunks_total,
                payload_sha256=payload_sha256,
                meta=meta,
                start_data=start_data,
                send_chunks=send_selected_chunks,
                receipt_timeout=receipt_timeout,
                receipt_lookup=receipt_lookup,
            )


def build_thumbnail_jpeg(*, image_path: Path, max_side: int, quality: int) -> bytes:
    """Load a JPEG, resize it preserving aspect ratio, and re-encode as JPEG."""
    image = _load_and_resize_bgr(image_path=image_path, max_side=max_side)
    encode_params = [int(cv2.IMWRITE_JPEG_QUALITY), int(max(1, min(100, quality)))]
    ok, encoded = cv2.imencode(".jpg", image, encode_params)
    if not ok:
        raise RuntimeError("No se pudo re-encodear thumbnail JPEG")
    return encoded.tobytes()


def _load_and_resize_bgr(*, image_path: Path, max_side: int) -> Any:
    image = cv2.imread(str(image_path), cv2.IMREAD_COLOR)
    if image is None:
        try:
            from PIL import Image
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError(f"No se pudo decodificar imagen: {image_path}") from exc

        try:
            if image_path.suffix.lower() == ".avif":
                import pillow_avif  # noqa: F401
            with Image.open(image_path) as pil_image:
                pil_image = pil_image.convert("RGB")
                try:
                    import numpy as np
                except ImportError as exc:  # pragma: no cover
                    raise RuntimeError("No se pudo cargar numpy para decodificar imagen.") from exc
                rgb = np.array(pil_image)
                image = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        except Exception as exc:
            raise RuntimeError(f"No se pudo decodificar imagen: {image_path}") from exc
    height, width = image.shape[:2]
    longest_side = max(height, width)
    if longest_side <= int(max_side):
        return image
    scale = float(max_side) / float(longest_side)
    new_width = max(1, int(round(width * scale)))
    new_height = max(1, int(round(height * scale)))
    return cv2.resize(image, (new_width, new_height), interpolation=cv2.INTER_AREA)


def _encode_avif_from_bgr(*, image_bgr: Any, quality: int, speed: int) -> bytes:
    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("Para enviar AVIF instala 'pillow' y 'pillow-avif-plugin'.") from exc

    try:
        import pillow_avif  # noqa: F401
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("Para enviar AVIF instala 'pillow-avif-plugin'.") from exc

    quality_int = max(0, min(100, int(quality)))
    speed_int = max(0, min(10, int(speed)))
    image_rgb = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2RGB)
    pil_image = Image.fromarray(image_rgb)
    buffer = io.BytesIO()
    try:
        pil_image.save(buffer, format="AVIF", quality=quality_int, speed=speed_int)
    except TypeError:
        pil_image.save(buffer, format="AVIF", quality=quality_int)
    return buffer.getvalue()


def build_thumbnail(
    *,
    image_path: Path,
    max_side: int,
    quality: int,
    image_format: str,
    avif_speed: int = 6,
) -> bytes:
    """Build a resized thumbnail and encode it as JPEG or AVIF."""
    image_format_norm = normalize_image_format(image_format)
    if image_format_norm == "jpeg":
        return build_thumbnail_jpeg(image_path=image_path, max_side=max_side, quality=quality)
    if image_format_norm != "avif":
        raise ValueError(f"Formato de imagen no soportado: {image_format!r}")

    image = _load_and_resize_bgr(image_path=image_path, max_side=max_side)
    return _encode_avif_from_bgr(image_bgr=image, quality=quality, speed=avif_speed)


def encode_image_to_avif_bytes(*, image_path: Path, quality: int, avif_speed: int = 6) -> bytes:
    """Encode an existing image file to AVIF and return the encoded bytes."""
    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("Para enviar AVIF instala 'pillow' y 'pillow-avif-plugin'.") from exc

    try:
        import pillow_avif  # noqa: F401
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("Para enviar AVIF instala 'pillow-avif-plugin'.") from exc

    quality_int = max(0, min(100, int(quality)))
    speed_int = max(0, min(10, int(avif_speed)))
    with Image.open(image_path) as image:
        image = image.convert("RGB")
        buffer = io.BytesIO()
        try:
            image.save(buffer, format="AVIF", quality=quality_int, speed=speed_int)
        except TypeError:
            image.save(buffer, format="AVIF", quality=quality_int)
    return buffer.getvalue()
