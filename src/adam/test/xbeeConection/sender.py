#!/usr/bin/env python3
"""
XBee Sender (modo transparente) para Raspberry Pi / Linux.

Env vars (mismos nombres que receiver.py):
  - ARU_SERIAL_PORT: ruta o "auto" (default: auto)
  - ARU_SERIAL_BAUD: baudrate (default: 9600)
  - ARU_SERIAL_PARITY: none|even|odd (default: none)
  - ARU_SERIAL_TIMEOUT: timeout de lectura en segundos (default: 1)
  - ARU_DEVICE_MAC / ARU_MAC: MAC a incluir en el payload (opcional)
  - ARU_TS_MODE: boot|epoch (default: boot)
      - boot: ms desde inicio del proceso (equiv. a millis() en ESP32)
      - epoch: ms desde Unix epoch

Ejemplos:
  - Enviar un mensaje de texto:
      python3 src/adam/test/xbeeConection/sender.py --mac auto --type heartbeat --data '{"temp":25.4,"do":7.1,"type":"adam"}' --count 0 --interval 5 --wait-ack --ack-timeout 5

  - Enviar una lectura sensor (una vez):
      python3 src/adam/scripts/sender.py --mac AA:BB:CC:DD:EE:FF --type sensor --data '{"temp":25.4,"do":7.1}'

  - Enviar heartbeat cada 2s (infinito) y esperar ACK:
      python3 src/adam/scripts/sender.py --mac AA:BB:CC:DD:EE:FF --type heartbeat --count 0 --interval 2 --wait-ack

  - Enviar una línea cruda (no JSON):
      python3 src/adam/scripts/sender.py --raw-line 'hola receptor'
"""

from __future__ import annotations

import argparse
import glob
import json
import logging
import os
from pathlib import Path
import pwd
import grp
import re
import stat
import sys
import time
import uuid

try:
    import serial
except ModuleNotFoundError as exc:
    raise SystemExit(
        "Falta la dependencia 'pyserial' (módulo 'serial'). Instala en tu entorno:\n"
        "  python3 -m pip install pyserial\n"
        "Si usas uv:\n"
        "  uv sync\n"
    ) from exc

# ============================================
# CONFIGURACIÓN (defaults por env)
# ============================================

SERIAL_PORT_DEFAULT = os.getenv("ARU_SERIAL_PORT", "auto").strip()
_BAUD_RAW = os.getenv("ARU_SERIAL_BAUD", "9600")
if _BAUD_RAW is None or _BAUD_RAW.strip() == "":
    BAUD_RATE_DEFAULT = 9600
else:
    try:
        BAUD_RATE_DEFAULT = int(_BAUD_RAW, 10)
    except ValueError as exc:
        raise ValueError(
            f"ARU_SERIAL_BAUD debe ser un entero (por ejemplo 9600). Valor recibido: {_BAUD_RAW!r}"
        ) from exc

_PARITY_NAME = os.getenv("ARU_SERIAL_PARITY", "none").strip().lower()
PARITY_DEFAULT = {
    "none": serial.PARITY_NONE,
    "even": serial.PARITY_EVEN,
    "odd": serial.PARITY_ODD,
    "n": serial.PARITY_NONE,
    "e": serial.PARITY_EVEN,
    "o": serial.PARITY_ODD,
}.get(_PARITY_NAME, serial.PARITY_NONE)

BYTESIZE = serial.EIGHTBITS
STOPBITS = serial.STOPBITS_ONE

_TIMEOUT_RAW = os.getenv("ARU_SERIAL_TIMEOUT", "1")
try:
    SERIAL_TIMEOUT_DEFAULT = float(_TIMEOUT_RAW)
except ValueError:
    SERIAL_TIMEOUT_DEFAULT = 1.0

TS_MODE_DEFAULT = os.getenv("ARU_TS_MODE", "boot").strip().lower() or "boot"
_SUPPORTED_TS_MODES = {"boot", "epoch"}

# Logging
_LOG_LEVEL_RAW = os.getenv("ARU_LOG_LEVEL", "INFO").strip()
if _LOG_LEVEL_RAW.isdigit():
    LOG_LEVEL = int(_LOG_LEVEL_RAW, 10)
else:
    LOG_LEVEL = getattr(logging, _LOG_LEVEL_RAW.upper(), logging.INFO)

logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger(__name__)

# ============================================
# NORMALIZACIÓN DE MAC
# ============================================

_MAC_HEX_12_RE = re.compile(r"^[0-9a-fA-F]{12}$")


def normalize_mac(value: str | None) -> str | None:
    """Normaliza MAC a formato AA:BB:CC:DD:EE:FF cuando es posible."""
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
    """Detecta una MAC estable del host (eth0/wlan0/primera disponible)."""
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
        # uuid.getnode() usa "random" si no puede leer MAC; en ese caso setea el bit multicast.
        if (node >> 40) % 2 == 0:
            mac = ":".join(f"{(node >> (8 * i)) & 0xFF:02X}" for i in reversed(range(6)))
            return normalize_mac(mac)
    except Exception:
        pass

    return None


# ============================================
# DIAGNÓSTICO DE DISPOSITIVOS SERIAL
# ============================================


def _describe_device_path(path: str) -> str:
    try:
        if not path:
            return "(vacío)"

        if path.strip().lower() == "auto":
            return "auto"

        device = Path(path)
        if not device.exists():
            candidates = (
                sorted(glob.glob("/dev/ttyUSB*"))
                + sorted(glob.glob("/dev/ttyACM*"))
                + sorted(glob.glob("/dev/ttyAMA*"))
                + sorted(glob.glob("/dev/ttyS*"))
                + sorted(glob.glob("/dev/serial0"))
                + sorted(glob.glob("/dev/serial1"))
                + sorted(glob.glob("/dev/serial/by-id/*"))
            )
            suffix = f" (disponibles: {', '.join(candidates)})" if candidates else " (no hay candidatos en /dev)"
            return f"{path} no existe{suffix}"

        st = device.stat()
        mode = stat.filemode(st.st_mode)
        try:
            owner = pwd.getpwuid(st.st_uid).pw_name
        except KeyError:
            owner = str(st.st_uid)
        try:
            group = grp.getgrgid(st.st_gid).gr_name
        except KeyError:
            group = str(st.st_gid)
        return f"{path} ({mode} {owner}:{group})"
    except Exception as exc:
        return f"{path} (no se pudo inspeccionar: {exc})"


def _serial_candidates(port_spec: str) -> list[str]:
    spec = (port_spec or "").strip()
    if spec.lower() in {"", "auto"}:
        patterns = [
            "/dev/serial/by-id/*",
            "/dev/serial0",
            "/dev/serial1",
            "/dev/ttyUSB*",
            "/dev/ttyACM*",
            "/dev/ttyAMA*",
            "/dev/ttyS*",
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


def _load_json_dict(data_arg: str) -> dict:
    if data_arg is None:
        return {}

    raw = data_arg
    if raw.startswith("@"):
        raw = Path(raw[1:]).read_text(encoding="utf-8")

    raw = raw.strip()
    if raw == "":
        return {}

    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("--data debe ser un objeto JSON (por ejemplo '{\"temp\":25}').")
    return value


class XBeeSender:
    def __init__(
        self,
        *,
        port_spec: str,
        baud_rate: int,
        parity: str,
        timeout: float,
        ts_mode: str = TS_MODE_DEFAULT,
    ) -> None:
        self.port_spec = port_spec
        self.baud_rate = baud_rate
        self.parity = parity
        self.timeout = timeout
        self.ts_mode = (ts_mode or "boot").strip().lower()
        if self.ts_mode not in _SUPPORTED_TS_MODES:
            raise ValueError(f"ts_mode inválido: {self.ts_mode!r} (usa: {', '.join(sorted(_SUPPORTED_TS_MODES))})")
        self._start_monotonic = time.monotonic()

        self.serial: serial.Serial | None = None
        self.serial_port: str | None = None

    def open(self) -> None:
        last_exc: Exception | None = None
        candidates = _serial_candidates(self.port_spec)

        if (self.port_spec or "").strip().lower() in {"", "auto"}:
            logger.info("Seleccionando puerto serial automáticamente (candidatos=%s)", len(candidates))
        elif any(ch in (self.port_spec or "") for ch in "*?[]"):
            logger.info("Buscando puertos serial con patrón %r (candidatos=%s)", self.port_spec, len(candidates))
        else:
            logger.info("Abriendo serial: %s", _describe_device_path(self.port_spec))

        for port in candidates or [self.port_spec]:
            try:
                logger.info("Intentando serial: %s", _describe_device_path(port))
                self.serial = serial.Serial(
                    port=port,
                    baudrate=self.baud_rate,
                    bytesize=BYTESIZE,
                    parity=self.parity,
                    stopbits=STOPBITS,
                    timeout=self.timeout,
                )
                self.serial_port = port
                self.serial.reset_input_buffer()
                parity_display = {
                    serial.PARITY_NONE: "none",
                    serial.PARITY_EVEN: "even",
                    serial.PARITY_ODD: "odd",
                }.get(self.parity, str(self.parity))
                logger.info("Serial abierto: %s @ %s baud (parity=%s)", port, self.baud_rate, parity_display)
                return
            except serial.SerialException as exc:
                last_exc = exc
                logger.warning("No se pudo abrir %s: %s", port, exc)

        msg = f"No se pudo inicializar el puerto serial (ARU_SERIAL_PORT={self.port_spec!r})"
        if last_exc is not None:
            raise RuntimeError(f"{msg}. Último error: {last_exc}") from last_exc
        raise RuntimeError(msg)

    def close(self) -> None:
        if self.serial and self.serial.is_open:
            self.serial.close()
        self.serial = None

    def send_line(self, line: str) -> None:
        if not self.serial or not self.serial.is_open:
            raise RuntimeError("Serial no está abierto")

        payload = line
        if not payload.endswith("\n"):
            payload += "\n"
        raw = payload.encode("utf-8")
        self.serial.write(raw)
        self.serial.flush()

    def send_json(self, payload: dict) -> None:
        self.send_line(json.dumps(payload, ensure_ascii=False))

    def send_message(
        self,
        *,
        device_mac: str,
        msg_type: str,
        data: dict,
        ts_ms: int | None = None,
        msg_id: str | int | None = None,
    ) -> dict:
        if ts_ms is None:
            if self.ts_mode == "epoch":
                ts_ms = int(time.time() * 1000)
            else:
                ts_ms = int((time.monotonic() - self._start_monotonic) * 1000)
        payload = {
            "id": msg_id,
            "mac": normalize_mac(device_mac) or device_mac,
            "ts": int(ts_ms),
            "type": str(msg_type),
            "data": data or {},
        }
        if msg_id is None:
            payload.pop("id", None)
        self.send_json(payload)
        return payload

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


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Enviar mensajes por XBee (serial) en JSON por línea.")
    parser.add_argument("--port", default=SERIAL_PORT_DEFAULT, help="Puerto serial (ej: /dev/ttyUSB0) o 'auto'.")
    parser.add_argument("--baud", type=int, default=BAUD_RATE_DEFAULT, help="Baudrate (default: 9600).")
    parser.add_argument(
        "--parity",
        default=_PARITY_NAME,
        choices=["none", "even", "odd", "n", "e", "o"],
        help="Paridad (default desde ARU_SERIAL_PARITY).",
    )
    parser.add_argument("--timeout", type=float, default=SERIAL_TIMEOUT_DEFAULT, help="Timeout lectura (seg).")
    parser.add_argument(
        "--ts-mode",
        default=TS_MODE_DEFAULT,
        choices=sorted(_SUPPORTED_TS_MODES),
        help="Fuente para ts (default desde ARU_TS_MODE). 'boot' emula millis() del ESP32.",
    )

    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--raw-line", help="Enviar una línea cruda (se añade \\n si falta).")
    group.add_argument("--type", dest="msg_type", help="Tipo de mensaje (event|sensor|config|heartbeat|...).")

    parser.add_argument(
        "--mac",
        default=(os.getenv("ARU_DEVICE_MAC") or os.getenv("ARU_MAC") or "").strip() or None,
        help="MAC del dispositivo a incluir en el JSON (AA:BB:CC:DD:EE:FF) o 'auto' para detectar.",
    )
    parser.add_argument(
        "--id",
        dest="msg_id",
        default=None,
        help="msg_id/id a incluir en el envelope (top-level).",
    )
    parser.add_argument("--data", default="{}", help="JSON del campo data. Usa @archivo.json para leer de archivo.")
    parser.add_argument(
        "--ts",
        type=int,
        default=None,
        help="Timestamp ms explícito. Si se omite, usa --ts-mode (default: boot).",
    )

    parser.add_argument("--count", type=int, default=1, help="Número de mensajes (0=infinito).")
    parser.add_argument("--interval", type=float, default=1.0, help="Intervalo entre mensajes (seg).")
    parser.add_argument("--wait-ack", action="store_true", help="Leer una línea de respuesta (ACK) tras enviar.")
    parser.add_argument("--ack-timeout", type=float, default=2.0, help="Timeout para ACK (seg).")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    parity_name = (args.parity or "none").strip().lower()
    parity = {
        "none": serial.PARITY_NONE,
        "even": serial.PARITY_EVEN,
        "odd": serial.PARITY_ODD,
        "n": serial.PARITY_NONE,
        "e": serial.PARITY_EVEN,
        "o": serial.PARITY_ODD,
    }.get(parity_name, serial.PARITY_NONE)

    sender = XBeeSender(
        port_spec=args.port,
        baud_rate=args.baud,
        parity=parity,
        timeout=args.timeout,
        ts_mode=args.ts_mode,
    )
    sender.open()

    try:
        if args.raw_line is not None:
            sender.send_line(args.raw_line)
            logger.info("Enviado (raw): %r", args.raw_line)
            if args.wait_ack:
                ack = sender.read_line(timeout=args.ack_timeout)
                logger.info("ACK: %s", ack if ack is not None else "(timeout)")
            return 0

        mac_arg = (args.mac or "").strip() if args.mac is not None else ""
        if not mac_arg or mac_arg.lower() == "auto":
            detected = detect_host_mac()
            if not detected:
                parser.error(
                    "--mac es requerido cuando usas --type (o usa --mac auto si hay una interfaz con MAC válida)."
                )
            args.mac = detected
            logger.info("MAC detectada: %s", args.mac)

        data = _load_json_dict(args.data)

        remaining = int(args.count)
        while True:
            payload = sender.send_message(
                device_mac=args.mac,
                msg_type=args.msg_type,
                data=data,
                ts_ms=args.ts,
                msg_id=args.msg_id,
            )
            logger.info("Enviado: %s", json.dumps(payload, ensure_ascii=False))

            if args.wait_ack:
                ack = sender.read_line(timeout=args.ack_timeout)
                logger.info("ACK: %s", ack if ack is not None else "(timeout)")

            if remaining != 0:
                remaining -= 1
                if remaining <= 0:
                    break

            time.sleep(max(0.0, float(args.interval)))

    except KeyboardInterrupt:
        logger.info("Interrumpido por el usuario.")
    finally:
        sender.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
