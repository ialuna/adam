#!/usr/bin/env python3
"""
Utilidad para verificar que el XBee responde por UART (Raspberry Pi 5).

Prueba principal: entrar a modo comando AT con '+++' y leer respuestas.

Env vars (opcionales):
  - ARU_SERIAL_PORT: ruta o "auto" (default: auto)
  - ARU_SERIAL_BAUD: baudrate (default: 9600)
  - ARU_SERIAL_PARITY: none|even|odd (default: none)
  - ARU_SERIAL_TIMEOUT: timeout lectura en segundos (default: 1)

Ejemplos:
  - Probar y salir:
      python3 src/adam/scripts/xbeeConection.py --port /dev/serial0 --probe

  - Probar (auto) y luego escuchar:
      python3 src/adam/scripts/xbeeConection.py --probe --monitor
"""

from __future__ import annotations

import argparse
import glob
import os
from pathlib import Path
import stat
import time
from typing import Iterable

try:
    import serial
except ModuleNotFoundError as exc:
    raise SystemExit(
        "Falta la dependencia 'pyserial' (módulo 'serial'). Instala en tu entorno:\n"
        "  python3 -m pip install pyserial\n"
        "Si usas uv:\n"
        "  uv sync\n"
    ) from exc


def _describe_device_path(path: str) -> str:
    if not path:
        return "(vacío)"
    if path.strip().lower() == "auto":
        return "auto"
    p = Path(path)
    if not p.exists():
        return f"{path} (no existe)"
    try:
        st = p.stat()
        mode = stat.filemode(st.st_mode)
        resolved = ""
        try:
            if p.is_symlink():
                resolved = f" -> {p.resolve()}"
        except OSError:
            pass
        return f"{path}{resolved} ({mode} uid={st.st_uid} gid={st.st_gid})"
    except OSError as exc:
        return f"{path} (no se pudo inspeccionar: {exc})"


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


def _read_response(ser: serial.Serial, *, timeout: float, silence_window: float = 0.20) -> bytes:
    end = time.monotonic() + float(timeout)
    data = bytearray()
    last_rx: float | None = None
    while time.monotonic() < end:
        chunk = ser.read(128)
        if chunk:
            data.extend(chunk)
            last_rx = time.monotonic()
            continue
        if data and last_rx is not None and (time.monotonic() - last_rx) >= silence_window:
            break
        time.sleep(0.01)
    return bytes(data)


def _at(ser: serial.Serial, cmd: str, *, timeout: float = 1.0) -> str | None:
    ser.write(f"AT{cmd}\r".encode("ascii", errors="replace"))
    ser.flush()
    raw = _read_response(ser, timeout=timeout)
    if not raw:
        return None
    text = raw.decode("utf-8", errors="replace").strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    return lines[0]


def probe_xbee(
    ser: serial.Serial,
    *,
    guard_time: float = 1.2,
    timeout: float = 1.5,
    retries: int = 2,
) -> dict | None:
    """
    Retorna info básica si el XBee responde a AT, o None si no hay respuesta.
    """
    for attempt in range(1, int(retries) + 1):
        try:
            ser.reset_input_buffer()
            ser.reset_output_buffer()
        except Exception:
            pass

        time.sleep(float(guard_time))
        ser.write(b"+++")
        ser.flush()
        raw = _read_response(ser, timeout=timeout)
        if b"OK" not in raw:
            continue

        time.sleep(float(guard_time))

        version = _at(ser, "VR", timeout=timeout)
        sh = _at(ser, "SH", timeout=timeout)
        sl = _at(ser, "SL", timeout=timeout)
        ni = _at(ser, "NI", timeout=timeout)
        _at(ser, "CN", timeout=timeout)

        return {
            "firmware": version,
            "serial_high": sh,
            "serial_low": sl,
            "node_id": ni,
            "attempt": attempt,
        }

    return None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verifica conexión XBee por UART (AT probe + monitor opcional).")
    parser.add_argument("--port", default=os.getenv("ARU_SERIAL_PORT", "auto").strip(), help="Puerto o 'auto'.")
    parser.add_argument("--baud", type=int, default=int(os.getenv("ARU_SERIAL_BAUD", "9600") or "9600"))
    parser.add_argument(
        "--parity",
        default=os.getenv("ARU_SERIAL_PARITY", "none").strip().lower(),
        choices=["none", "even", "odd", "n", "e", "o"],
    )
    parser.add_argument("--timeout", type=float, default=float(os.getenv("ARU_SERIAL_TIMEOUT", "1") or "1"))
    parser.add_argument("--list", action="store_true", help="Lista candidatos y sale.")
    parser.add_argument("--probe", action="store_true", help="Intenta detectar XBee por '+++' + comandos AT.")
    parser.add_argument("--monitor", action="store_true", help="Escucha y muestra datos recibidos (Ctrl+C para salir).")
    return parser


def _parity_value(name: str) -> str:
    name = (name or "none").strip().lower()
    return {
        "none": serial.PARITY_NONE,
        "even": serial.PARITY_EVEN,
        "odd": serial.PARITY_ODD,
        "n": serial.PARITY_NONE,
        "e": serial.PARITY_EVEN,
        "o": serial.PARITY_ODD,
    }.get(name, serial.PARITY_NONE)


def _open_serial(
    *,
    port_spec: str,
    baud: int,
    parity: str,
    timeout: float,
) -> tuple[serial.Serial, str]:
    last_exc: Exception | None = None
    candidates = _serial_candidates(port_spec)
    for port in candidates or [port_spec]:
        try:
            ser = serial.Serial(
                port=port,
                baudrate=int(baud),
                bytesize=serial.EIGHTBITS,
                parity=parity,
                stopbits=serial.STOPBITS_ONE,
                timeout=float(timeout),
            )
            try:
                ser.reset_input_buffer()
                ser.reset_output_buffer()
            except Exception:
                pass
            return ser, port
        except serial.SerialException as exc:
            last_exc = exc

    msg = f"No se pudo abrir el puerto serial (port={port_spec!r})."
    if last_exc is not None:
        raise RuntimeError(f"{msg} Último error: {last_exc}") from last_exc
    raise RuntimeError(msg)


def _monitor(ser: serial.Serial) -> None:
    print("Escuchando datos... (Ctrl+C para salir)")
    buffer = ""
    while True:
        waiting = getattr(ser, "in_waiting", 0) or 0
        if not waiting:
            time.sleep(0.05)
            continue
        chunk = ser.read(waiting).decode("utf-8", errors="replace")
        buffer += chunk
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            if line.strip():
                print(line)
        if len(buffer) > 4096:
            buffer = buffer[-1024:]


def main(argv: Iterable[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    candidates = _serial_candidates(args.port)
    if args.list:
        print("Candidatos:")
        if not candidates:
            print("  (ninguno)")
        for c in candidates:
            print(f"  - {_describe_device_path(c)}")
        return 0

    parity = _parity_value(args.parity)
    print(f"Abriendo serial: port={args.port!r} baud={args.baud} parity={args.parity} timeout={args.timeout}")
    if args.port.strip().lower() in {"", "auto"}:
        print(f"Candidatos detectados: {len(candidates)}")
        for c in candidates[:10]:
            print(f"  - {_describe_device_path(c)}")
        if len(candidates) > 10:
            print("  ...")

    ser: serial.Serial | None = None
    try:
        ser, opened_port = _open_serial(port_spec=args.port, baud=args.baud, parity=parity, timeout=args.timeout)
        print(f"[OK] Serial abierto: {_describe_device_path(opened_port)}")

        if args.probe:
            print("Probando XBee (modo comando AT con '+++')...")
            info = probe_xbee(ser)
            if info is None:
                print("[NO] No hubo respuesta a '+++'/'AT'.")
                print("Sugerencias rápidas:")
                print("- Verifica TX/RX cruzados y GND común.")
                print("- Verifica que el XBee esté a 3.3V (no 5V) y mismo baud (default 9600).")
                print("- En Raspberry: habilita UART y desactiva consola serial en ese puerto.")
                print("- Si el XBee está en API mode, '+++' no responde (habría que probar API).")
            else:
                serial_number = " ".join(x for x in (info.get("serial_high"), info.get("serial_low")) if x) or None
                print("[OK] XBee respondió.")
                if info.get("firmware"):
                    print(f"  - Firmware (ATVR): {info['firmware']}")
                if serial_number:
                    print(f"  - Serial (ATSH/ATSL): {serial_number}")
                if info.get("node_id") is not None:
                    print(f"  - Node ID (ATNI): {info['node_id']!r}")

        if args.monitor:
            _monitor(ser)

        return 0
    except KeyboardInterrupt:
        print("\nDetenido por el usuario.")
        return 130
    finally:
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
