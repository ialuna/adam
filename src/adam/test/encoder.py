from __future__ import annotations

import time

from adam.sensors.as5600 import AS5600Encoder


def _format_reading(prefix: str, angle_deg: float, turn_count: int, total_angle: float) -> str:
    return (
        f"{prefix} | "
        f"Angulo: {angle_deg:7.2f} deg | "
        f"Vueltas: {turn_count:5d} | "
        f"Angulo total: {total_angle:10.2f} deg"
    )


def main() -> int:
    encoder = AS5600Encoder()

    print("Sistema iniciado")
    print("---------------------------")

    initial_reading = encoder.read()
    print(
        _format_reading(
            "Referencia inicial",
            initial_reading.angle_deg,
            initial_reading.turn_count,
            initial_reading.total_angle,
        )
    )
    last_print = time.time()

    try:
        while True:
            reading = encoder.read()
            if time.time() - last_print > 0.5:
                print(
                    _format_reading(
                        "Lectura",
                        reading.angle_deg,
                        reading.turn_count,
                        reading.total_angle,
                    )
                )
                last_print = time.time()
            time.sleep(0.01)
    except KeyboardInterrupt:
        final_reading = encoder.read()
        print(
            "\n"
            + _format_reading(
                "Lectura final",
                final_reading.angle_deg,
                final_reading.turn_count,
                final_reading.total_angle,
            )
        )
        print("\nMonitoreo interrumpido.")
        return 0
    finally:
        encoder.close()


if __name__ == "__main__":
    raise SystemExit(main())
