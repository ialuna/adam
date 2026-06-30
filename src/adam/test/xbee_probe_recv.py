#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from pathlib import Path
import glob

import serial


def _coerce_int(value: str | None, default: int) -> int:
    if value is None or value.strip() == "":
        return int(default)
    try:
        return int(value, 10)
    except ValueError:
        return int(default)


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


def main() -> int:
    parser = argparse.ArgumentParser(description="Leer y mostrar líneas recibidas desde un XBee (serial).")
    parser.add_argument("--port", default=os.getenv("ARU_SERIAL_PORT", "auto"), help="Ej: /dev/ttyUSB0")
    parser.add_argument("--baud", type=int, default=_coerce_int(os.getenv("ARU_SERIAL_BAUD"), 9600))
    parser.add_argument("--timeout", type=float, default=1.0, help="Timeout de lectura (s)")
    parser.add_argument("--max-lines", type=int, default=0, help="0 = infinito")
    args = parser.parse_args()

    port_candidates = _serial_candidates(args.port)
    if not port_candidates:
        print(f"ERROR: no se encontraron candidatos para --port={args.port!r}", file=sys.stderr)
        return 2

    ser = None
    chosen = None
    last_exc: Exception | None = None
    for candidate in port_candidates:
        try:
            ser = serial.Serial(
                port=candidate,
                baudrate=int(args.baud),
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=float(args.timeout),
            )
            chosen = candidate
            break
        except Exception as exc:
            last_exc = exc

    if ser is None or chosen is None:
        print(
            f"ERROR: no se pudo abrir ningún puerto (candidatos={len(port_candidates)}). Último error: {last_exc}",
            file=sys.stderr,
        )
        return 2

    with ser:
        try:
            ser.reset_input_buffer()
        except Exception:
            pass
        display = chosen
        try:
            if Path(chosen).exists():
                display = str(Path(chosen).resolve())
        except Exception:
            pass
        print(f"Escuchando {display} @ {args.baud} baud ... (Ctrl+C para salir)")
        count = 0
        while True:
            raw = ser.readline()
            if not raw:
                continue
            try:
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            except Exception:
                line = repr(raw)
            ts = dt.datetime.now().isoformat(timespec="seconds")
            print(f"[{ts}] RX: {line}")
            count += 1
            if args.max_lines and count >= int(args.max_lines):
                break

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
