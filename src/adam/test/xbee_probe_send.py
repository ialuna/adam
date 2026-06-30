#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
import glob
from pathlib import Path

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
    parser = argparse.ArgumentParser(description="Enviar líneas de prueba por un XBee (serial).")
    parser.add_argument("--port", default=os.getenv("ARU_SERIAL_PORT", "auto"), help="Ej: /dev/ttyUSB0")
    parser.add_argument("--baud", type=int, default=_coerce_int(os.getenv("ARU_SERIAL_BAUD"), 9600))
    parser.add_argument("--count", type=int, default=5, help="Cantidad de mensajes a enviar")
    parser.add_argument("--interval", type=float, default=1.0, help="Intervalo entre mensajes (s)")
    parser.add_argument("--text", default=None, help="Texto literal (si no, envía JSON)")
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
                timeout=1.0,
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
        display = chosen
        try:
            if Path(chosen).exists():
                display = str(Path(chosen).resolve())
        except Exception:
            pass
        print(f"Enviando por {display} @ {args.baud} baud ...")
        for i in range(int(args.count)):
            now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            if args.text is not None:
                line = f"{args.text} #{i+1} {now}"
            else:
                payload = {"type": "probe", "seq": i + 1, "ts": now, "host": os.uname().nodename}
                line = json.dumps(payload, ensure_ascii=False)
            ser.write((line + "\n").encode("utf-8"))
            try:
                ser.flush()
            except Exception:
                pass
            print(f"TX: {line}")
            time.sleep(float(args.interval))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
