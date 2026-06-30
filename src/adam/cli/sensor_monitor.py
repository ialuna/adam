"""CLI para probar los sensores de voltaje y corriente via ADS1115/ACS712.

Ejemplos rapidos:

- Ver configuracion efectiva:
  `PYTHONPATH=src ./.venv/bin/python -m adam.cli.sensor_monitor --show-config`
- Hacer una sola lectura:
  `PYTHONPATH=src ./.venv/bin/python -m adam.cli.sensor_monitor --once`
- Monitorear 60 lecturas cada 0.5 s:
  `PYTHONPATH=src ./.venv/bin/python -m adam.cli.sensor_monitor --iterations 60 --interval 0.5`
- Calibrar corriente y luego leer:
  `PYTHONPATH=src ./.venv/bin/python -m adam.cli.sensor_monitor --calibrate-current --once`
- Ejecutar el guardian una sola vez:
  `PYTHONPATH=src ./.venv/bin/python -m adam.cli.sensor_monitor --guardian --once`

Si el paquete esta instalado tambien puedes usar:

- `adamsensors --once`
- `adamguardian --once`
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

from adam.guardian import GuardianCheckResult, SensorGuardian
from adam.sensors.config import load_sensor_config
from adam.sensors import ElectrolysisSensorSuite

CLI_EXAMPLES = """Ejemplos:
  sensor_monitor.py --show-config
  sensor_monitor.py --once
  sensor_monitor.py --iterations 60 --interval 0.5
  sensor_monitor.py --calibrate-current --once
  sensor_monitor.py --guardian --once
  adamsensors --once
  adamguardian --once
"""


def _load_env_file() -> None:
    project_root = Path(__file__).resolve().parents[3]
    env_path = project_root / ".env"
    if env_path.is_file():
        load_dotenv(dotenv_path=env_path)


def _format_value(value: float | None, unit: str) -> str:
    if value is None:
        return f"n/a {unit}".strip()
    return f"{value:.3f} {unit}".strip()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Monitorea el sensor de voltaje y el sensor ACS712 del proyecto.",
        epilog=CLI_EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--guardian",
        action="store_true",
        help="Activa modo guardian de sobrecorriente usando el mismo stack ADS1115 del CLI.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Hace una sola lectura y sale.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=0.5,
        help="Intervalo entre lecturas en segundos (default: 0.5).",
    )
    parser.add_argument(
        "--iterations",
        type=int,
        help="Cantidad de lecturas antes de salir. Si se omite, monitorea indefinidamente.",
    )
    parser.add_argument(
        "--voltage-samples",
        type=int,
        help="Override de muestras para el sensor de voltaje.",
    )
    parser.add_argument(
        "--current-samples",
        type=int,
        help="Override de muestras para el sensor de corriente.",
    )
    parser.add_argument(
        "--calibrate-current",
        action="store_true",
        help="Calibra el punto cero del ACS712 antes de leer.",
    )
    parser.add_argument(
        "--calibration-samples",
        type=int,
        help="Cantidad de muestras para la calibracion del ACS712.",
    )
    parser.add_argument(
        "--no-prompt",
        action="store_true",
        help="No pide confirmacion antes de calibrar.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Imprime cada lectura en formato JSON lineal.",
    )
    parser.add_argument(
        "--show-config",
        action="store_true",
        help="Muestra la configuracion efectiva cargada para sensores.",
    )
    parser.add_argument(
        "--current-limit",
        type=float,
        help="Umbral de corriente para modo guardian en amperios.",
    )
    parser.add_argument(
        "--trigger-count",
        type=int,
        help="Cantidad de muestras consecutivas para disparar el trip en modo guardian.",
    )
    parser.add_argument(
        "--host",
        help="Host base del API de Adam para motor/stop en modo guardian.",
    )
    parser.add_argument(
        "--no-alarm",
        action="store_true",
        help="No encola alarma cuando el guardian dispara el trip.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        help="Nivel de logging para modo guardian (default: INFO).",
    )
    return parser


def _validate_args(args: argparse.Namespace) -> Optional[str]:
    if args.interval <= 0:
        return "--interval debe ser mayor a 0"
    if args.iterations is not None and args.iterations <= 0:
        return "--iterations debe ser mayor a 0"
    if args.voltage_samples is not None and args.voltage_samples <= 0:
        return "--voltage-samples debe ser mayor a 0"
    if args.current_samples is not None and args.current_samples <= 0:
        return "--current-samples debe ser mayor a 0"
    if args.calibration_samples is not None and args.calibration_samples <= 0:
        return "--calibration-samples debe ser mayor a 0"
    if args.current_limit is not None and args.current_limit <= 0:
        return "--current-limit debe ser mayor a 0"
    if args.trigger_count is not None and args.trigger_count <= 0:
        return "--trigger-count debe ser mayor a 0"
    return None


def _print_snapshot(snapshot, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(snapshot.to_dict(), ensure_ascii=False))
        return

    timestamp = snapshot.timestamp.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    address = "n/a" if snapshot.ads_address is None else hex(snapshot.ads_address)
    print(
        f"{timestamp} | ADS={address} | "
        f"Vadc={_format_value(snapshot.voltage_raw, 'V')} | "
        f"Vreal={_format_value(snapshot.voltage, 'V')} | "
        f"Vacs={_format_value(snapshot.current_sensor_voltage, 'V')} | "
        f"I={_format_value(snapshot.current, 'A')} | "
        f"P={_format_value(snapshot.power, 'W')}"
    )


def _print_unavailable_error(suite: ElectrolysisSensorSuite) -> None:
    diagnostics = suite.diagnostics().get("ads1115", {})
    print("Error: no se pudo inicializar el ADS1115.", file=sys.stderr)
    error = diagnostics.get("error")
    if error:
        print(f"Detalle: {error}", file=sys.stderr)
    scanned = diagnostics.get("scanned_addresses") or []
    if scanned:
        print(
            "Direcciones I2C detectadas: " + ", ".join(scanned),
            file=sys.stderr,
        )


def _format_guardian_result(result: GuardianCheckResult) -> str:
    snapshot = result.snapshot
    timestamp = snapshot.timestamp.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    address = "n/a" if snapshot.ads_address is None else hex(snapshot.ads_address)
    return (
        f"{timestamp} | status={result.status} | ADS={address} | "
        f"V={_format_value(snapshot.voltage, 'V')} | "
        f"I={_format_value(snapshot.current, 'A')} | "
        f"P={_format_value(snapshot.power, 'W')} | "
        f"limit={result.current_limit_a:.3f}A | "
        f"n={result.consecutive_over}/{result.trigger_count}"
    )


def _run_guardian(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    guardian = SensorGuardian(
        host=args.host,
        current_limit_a=args.current_limit,
        poll_sec=args.interval,
        trigger_count=args.trigger_count,
        alarm_enabled=False if args.no_alarm else None,
    )

    try:
        iterations = 1 if args.once else args.iterations
        count = 0
        while True:
            result = guardian.check_once()
            if args.json:
                print(json.dumps(result.to_dict(), ensure_ascii=False))
            else:
                print(_format_guardian_result(result))
            count += 1
            if iterations is not None and count >= iterations:
                return 0
            time.sleep(guardian.resolved_poll_sec())
    except KeyboardInterrupt:
        if not args.json:
            print("\nMonitoreo interrumpido.")
        return 0
    finally:
        guardian.close()


def main(argv: Optional[list[str]] = None) -> int:
    _load_env_file()
    parser = build_parser()
    args = parser.parse_args(argv)

    error = _validate_args(args)
    if error:
        print(f"Error: {error}", file=sys.stderr)
        return 2

    if args.guardian:
        return _run_guardian(args)

    if (
        args.show_config
        and not args.once
        and args.iterations is None
        and not args.calibrate_current
    ):
        print(json.dumps(load_sensor_config(), indent=2, ensure_ascii=False))
        return 0

    suite = ElectrolysisSensorSuite()

    try:
        if args.show_config:
            print(json.dumps(suite.config, indent=2, ensure_ascii=False))

        if not suite.connected:
            _print_unavailable_error(suite)
            return 1

        if args.calibrate_current:
            if not args.no_prompt:
                try:
                    input(
                        "Asegurate de que no haya corriente pasando por el ACS712 y presiona Enter para calibrar..."
                    )
                except EOFError:
                    pass
            zero_value = suite.calibrate_current(samples=args.calibration_samples)
            if zero_value is None:
                print("Error: no se pudo calibrar el sensor de corriente.", file=sys.stderr)
                return 1
            if not args.json:
                print(f"Calibracion completada. Punto cero: {zero_value:.4f} V")

        if args.once:
            iterations = 1
        else:
            iterations = args.iterations

        count = 0
        while True:
            snapshot = suite.read_snapshot(
                voltage_samples=args.voltage_samples,
                current_samples=args.current_samples,
            )
            _print_snapshot(snapshot, as_json=args.json)
            count += 1

            if iterations is not None and count >= iterations:
                return 0

            time.sleep(args.interval)

    except KeyboardInterrupt:
        if not args.json:
            print("\nMonitoreo interrumpido.")
        return 0
    finally:
        suite.close()


if __name__ == "__main__":
    raise SystemExit(main())


def guardian_main(argv: Optional[list[str]] = None) -> int:
    forwarded = ["--guardian"]
    if argv is not None:
        forwarded.extend(argv)
    else:
        forwarded.extend(sys.argv[1:])
    return main(forwarded)
