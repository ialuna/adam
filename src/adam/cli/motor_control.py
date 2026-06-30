import argparse
import datetime as dt
import os
import sys
import time
import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

# Examples:
# python -m adam.cli.motor_control -d adelante -s 0.2 -t 15
# python -m adam.cli.motor_control -d atras -s 0.5 -t 15
# python -m adam.cli.motor_control --calibration -t 60
# python -m adam.cli.motor_control --calibration --calibration-turns 2.5 -t 60
try:
    import termios
    import tty
except Exception:  # pragma: no cover - platform specific
    termios = None
    tty = None

from adam.motor.motor import MOTOR_CONFIG, _get_controller, _release_controller
from adam.distributed_lock import acquire_distributed_lock, release_distributed_lock
from adam.motor.calibration_runtime import (
    encoder_tolerance_deg,
    save_motor_calibration,
    turns_to_total_degrees,
)
from adam.runtime_config import get_runtime_float
from adam.safety import get_safety_trip_state
from adam.sensors.as5600 import AS5600Encoder, EncoderReading

DEFAULT_GUARD_POLL_SEC = 0.2
DEFAULT_GUARD_CHIP_NAME = "gpiochip0"
DEFAULT_GUARD_GPIO_A = 20
DEFAULT_GUARD_GPIO_B = 21
DEFAULT_BACKWARD_GUARD_GPIO_A = 7
DEFAULT_BACKWARD_GUARD_GPIO_B = 6
BACKWARD_GUARD_INACTIVE_VALUES = (0, 0)
DEFAULT_ENCODER_PRINT_SEC = 0.5
DEFAULT_ENCODER_BUS = 1
DEFAULT_ENCODER_ADDRESS = 0x36
DEFAULT_FINAL_SENSOR_SETTLE_SEC = 0.1
DEFAULT_CALIBRATION_SPEED = 0.9
DEFAULT_CALIBRATION_TIMEOUT_SEC = 60.0
MOTOR_OPERATION_LOCK_KEY = "adam:motor:operation"


def _parse_direction(raw: str) -> Optional[int]:
    value = raw.strip().lower()
    if value in {"a", "adelante", "f", "forward", "1", "+1"}:
        return 1
    if value in {"r", "atras", "b", "backward", "reverse", "-1"}:
        return -1
    return None


def _prompt_direction() -> int:
    while True:
        raw = input("Direccion [adelante/atras]: ").strip()
        parsed = _parse_direction(raw)
        if parsed is not None:
            return parsed
        print("Valor invalido. Usa 'adelante' o 'atras'.")


def _prompt_float(label: str, default: float, min_value: float, max_value: float) -> float:
    while True:
        raw = input(f"{label} [{default}]: ").strip()
        if not raw:
            return default
        try:
            value = float(raw)
        except ValueError:
            print("Ingresa un numero valido.")
            continue
        if value < min_value or value > max_value:
            print(f"El valor debe estar entre {min_value} y {max_value}.")
            continue
        return value


def _validate_inputs(
    speed: float,
    duration: float,
    *,
    encoder_print_sec: float,
    encoder_bus: int,
    encoder_address: int,
) -> Tuple[float, float]:
    if speed < 0.0 or speed > 1.0:
        raise ValueError("La velocidad debe estar entre 0.0 y 1.0.")
    if duration <= 0.0:
        raise ValueError("La duracion debe ser mayor a 0.")
    if encoder_print_sec <= 0.0:
        raise ValueError("El intervalo de impresion del encoder debe ser mayor a 0.")
    if encoder_bus < 0:
        raise ValueError("El bus I2C del encoder debe ser mayor o igual a 0.")
    if encoder_address < 0 or encoder_address > 0x7F:
        raise ValueError("La direccion I2C del encoder debe estar entre 0x00 y 0x7F.")
    return speed, duration


def _key_available() -> bool:
    if not sys.stdin.isatty():
        return False
    try:
        import select

        return bool(select.select([sys.stdin], [], [], 0)[0])
    except Exception:
        return False


class _RawTerminal:
    def __init__(self) -> None:
        self._fd = None
        self._original = None

    def __enter__(self):
        if termios is None or tty is None:
            return self
        self._fd = sys.stdin.fileno()
        self._original = termios.tcgetattr(self._fd)
        tty.setcbreak(self._fd)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._fd is None or self._original is None:
            return False
        termios.tcsetattr(self._fd, termios.TCSADRAIN, self._original)
        return False


def _parse_i2c_address(raw: str) -> int:
    try:
        return int(raw, 0)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "Direccion I2C invalida. Usa decimal o hexadecimal, por ejemplo 0x36."
        ) from exc


def _get_dynamic_float_setting(name: str, default: float) -> float:
    try:
        runtime_value = get_runtime_float(name)
    except Exception:
        runtime_value = None
    if runtime_value is not None:
        return float(runtime_value)
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return float(default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        print(f"Valor invalido para {name}={raw!r}. Usando {default}.")
        return float(default)


def _motor_guard_poll_setting() -> float:
    poll = _get_dynamic_float_setting("CAPTURE_MOTOR_GUARD_POLL_SEC", DEFAULT_GUARD_POLL_SEC)
    return max(0.05, float(poll))


def _backward_guard_poll_setting() -> float:
    try:
        runtime_value = get_runtime_float("CAPTURE_MOTOR_BACKWARD_GUARD_POLL_SEC")
    except Exception:
        runtime_value = None
    if runtime_value is not None:
        return max(0.05, float(runtime_value))

    raw = os.getenv("CAPTURE_MOTOR_BACKWARD_GUARD_POLL_SEC")
    if raw is None or raw.strip() == "":
        return _motor_guard_poll_setting()
    try:
        return max(0.05, float(raw))
    except (TypeError, ValueError):
        print(
            "Valor invalido para CAPTURE_MOTOR_BACKWARD_GUARD_POLL_SEC="
            f"{raw!r}. Usando {_motor_guard_poll_setting()}."
        )
        return _motor_guard_poll_setting()


def _gpio_setting(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return int(default)
    try:
        return int(raw, 10)
    except (TypeError, ValueError):
        print(f"Valor invalido para {name}={raw!r}. Usando {default}.")
        return int(default)


def _guard_chip_setting() -> str:
    raw = os.getenv("CAPTURE_MOTOR_GUARD_CHIP_NAME", DEFAULT_GUARD_CHIP_NAME).strip()
    return raw or DEFAULT_GUARD_CHIP_NAME


def _backward_guard_chip_setting() -> str:
    raw = os.getenv("CAPTURE_MOTOR_BACKWARD_GUARD_CHIP_NAME")
    if raw is None or raw.strip() == "":
        return _guard_chip_setting()
    raw = raw.strip()
    return raw or _guard_chip_setting()


class _GuardGPIOReader:
    def __init__(
        self,
        *,
        gpio_a: int,
        gpio_b: int,
        chip_name: str,
        bias: str = "pull_down",
        consumer: str = "motor_guard",
    ) -> None:
        try:
            import gpiod
        except Exception as exc:  # pragma: no cover - hardware dependency
            raise RuntimeError(f"gpiod no disponible: {exc}") from exc

        self._gpio_a = int(gpio_a)
        self._gpio_b = int(gpio_b)
        self._chip = gpiod.Chip(chip_name)
        self._line_a = self._chip.get_line(self._gpio_a)
        self._line_b = self._chip.get_line(self._gpio_b)
        request_flags = 0
        if bias == "pull_down":
            request_flags = getattr(gpiod, "LINE_REQ_FLAG_BIAS_PULL_DOWN", 0)
        elif bias == "pull_up":
            request_flags = getattr(gpiod, "LINE_REQ_FLAG_BIAS_PULL_UP", 0)
        self._line_a.request(
            consumer=consumer,
            type=gpiod.LINE_REQ_DIR_IN,
            flags=request_flags,
        )
        self._line_b.request(
            consumer=consumer,
            type=gpiod.LINE_REQ_DIR_IN,
            flags=request_flags,
        )

    @property
    def gpio_a(self) -> int:
        return self._gpio_a

    @property
    def gpio_b(self) -> int:
        return self._gpio_b

    def read_values(self) -> tuple[int, int]:
        return int(self._line_a.get_value()), int(self._line_b.get_value())

    def close(self) -> None:
        if self._line_a is not None:
            try:
                self._line_a.release()
            except Exception:
                pass
        if self._line_b is not None:
            try:
                self._line_b.release()
            except Exception:
                pass
        if self._chip is not None:
            try:
                self._chip.close()
            except Exception:
                pass
        self._line_a = None
        self._line_b = None
        self._chip = None


def _try_open_guard_reader() -> _GuardGPIOReader | None:
    return _try_open_named_guard_reader(
        gpio_a_env="CAPTURE_MOTOR_GUARD_GPIO_A",
        gpio_b_env="CAPTURE_MOTOR_GUARD_GPIO_B",
        default_gpio_a=DEFAULT_GUARD_GPIO_A,
        default_gpio_b=DEFAULT_GUARD_GPIO_B,
        chip_name=_guard_chip_setting(),
        bias="pull_down",
        consumer="motor_guard_forward",
        label="GPIO guard de avance",
    )


def _try_open_backward_guard_reader() -> _GuardGPIOReader | None:
    return _try_open_named_guard_reader(
        gpio_a_env="CAPTURE_MOTOR_BACKWARD_GUARD_GPIO_A",
        gpio_b_env="CAPTURE_MOTOR_BACKWARD_GUARD_GPIO_B",
        default_gpio_a=DEFAULT_BACKWARD_GUARD_GPIO_A,
        default_gpio_b=DEFAULT_BACKWARD_GUARD_GPIO_B,
        chip_name=_backward_guard_chip_setting(),
        bias="pull_down",
        consumer="motor_guard_backward",
        label="GPIO guard de retroceso",
    )


def _try_open_named_guard_reader(
    *,
    gpio_a_env: str,
    gpio_b_env: str,
    default_gpio_a: int,
    default_gpio_b: int,
    chip_name: str,
    bias: str,
    consumer: str,
    label: str,
) -> _GuardGPIOReader | None:
    gpio_a = _gpio_setting(gpio_a_env, default_gpio_a)
    gpio_b = _gpio_setting(gpio_b_env, default_gpio_b)
    if gpio_a == gpio_b:
        print(f"{label} no inicializado: GPIO A y B son iguales ({gpio_a}).")
        return None
    try:
        return _GuardGPIOReader(
            gpio_a=gpio_a,
            gpio_b=gpio_b,
            chip_name=chip_name,
            bias=bias,
            consumer=consumer,
        )
    except Exception as exc:  # pragma: no cover - hardware dependency
        print(
            f"No se pudo inicializar {label} (chip={chip_name} gpio_a={gpio_a} gpio_b={gpio_b}): {exc}"
        )
        return None


def _resolve_guard_poll(value: float | None, *, direction: int) -> float:
    default_poll = _motor_guard_poll_setting() if direction > 0 else _backward_guard_poll_setting()
    if value is None:
        return default_poll
    try:
        return max(0.05, float(value))
    except (TypeError, ValueError):
        print(f"Valor invalido para guard-poll-sec={value!r}. Usando default.")
        return default_poll


def _format_encoder_reading(reading: EncoderReading, *, label: str = "Encoder") -> str:
    return (
        f"{label}: angulo={reading.angle_deg:7.2f} deg | "
        f"vueltas={reading.turn_count:5d} | "
        f"angulo total={reading.total_angle:10.2f} deg"
    )


def _format_guard_reading(
    guard: _GuardGPIOReader | None,
    gpio_values: tuple[int, int] | None,
    *,
    label: str = "GPIO guard",
) -> str:
    if guard is None:
        return f"{label}: desactivado"
    if gpio_values is None:
        return f"{label}: GPIO {guard.gpio_a}=n/a | GPIO {guard.gpio_b}=n/a"
    return f"{label}: GPIO {guard.gpio_a}={gpio_values[0]} | GPIO {guard.gpio_b}={gpio_values[1]}"


def _format_feedback_line(
    *,
    guard: _GuardGPIOReader | None,
    gpio_values: tuple[int, int] | None,
    encoder_reading: EncoderReading | None,
    label: str = "Sensores",
) -> str:
    parts: list[str] = []
    if guard is not None:
        parts.append(_format_guard_reading(guard, gpio_values))
    if encoder_reading is not None:
        parts.append(_format_encoder_reading(encoder_reading))
    if not parts:
        return f"{label}: sin sensores activos"
    return f"{label} | " + " | ".join(parts)


def _read_guard_feedback(
    guard: _GuardGPIOReader | None,
    *,
    inactive_values: tuple[int, int],
    error_prefix: str,
) -> tuple[int, int] | None:
    if guard is None:
        return None
    try:
        return guard.read_values()
    except Exception as exc:  # pragma: no cover - hardware dependency
        print(f"{error_prefix}: {exc}")
        return inactive_values


def _read_encoder_feedback(
    encoder: AS5600Encoder | None,
    *,
    error_prefix: str,
) -> EncoderReading | None:
    if encoder is None:
        return None
    try:
        return encoder.read()
    except Exception as exc:  # pragma: no cover - hardware dependency
        print(f"{error_prefix}: {exc}")
        return None


def _try_open_encoder(*, bus_number: int, address: int) -> AS5600Encoder | None:
    try:
        return AS5600Encoder(bus_number=bus_number, address=address)
    except Exception as exc:  # pragma: no cover - hardware dependency
        print(
            "No se pudo inicializar el encoder AS5600 "
            f"(bus={bus_number} address=0x{address:02X}): {exc}"
        )
        return None


def _target_reached(reading: EncoderReading | None, *, target_total_deg: float, tolerance_deg: float) -> bool:
    if reading is None:
        return False
    return abs(reading.total_angle) + max(0.0, float(tolerance_deg)) >= max(0.0, float(target_total_deg))


def _prompt_turns() -> float:
    while True:
        raw = input("Numero de vueltas [decimales permitidos]: ").strip()
        try:
            turns = float(raw)
        except ValueError:
            print("Ingresa un numero valido.")
            continue
        if turns < 0.0:
            print("El numero de vueltas debe ser mayor o igual a 0.")
            continue
        return turns


def _calibration_timeout(default: float | None) -> float:
    if default is not None:
        return max(0.1, float(default))
    runtime_forward = _get_dynamic_float_setting("CAPTURE_MOTOR_FORWARD_DURATION", DEFAULT_CALIBRATION_TIMEOUT_SEC)
    runtime_backward = _get_dynamic_float_setting("CAPTURE_MOTOR_BACKWARD_DURATION", DEFAULT_CALIBRATION_TIMEOUT_SEC)
    return max(DEFAULT_CALIBRATION_TIMEOUT_SEC, float(runtime_forward), float(runtime_backward))


def _motor_lock_ttl() -> int:
    raw = os.getenv("CAPTURE_MOTOR_OPERATION_TTL_SEC", "3600").strip()
    try:
        ttl = int(raw, 10)
    except ValueError:
        ttl = 3600
    return max(60, ttl)


def _acquire_motor_operation_lock(token: str) -> bool:
    return acquire_distributed_lock(
        MOTOR_OPERATION_LOCK_KEY,
        token,
        ttl_sec=_motor_lock_ttl(),
        busy_log_message=None,
    )


def _release_motor_operation_lock(token: str) -> None:
    release_distributed_lock(MOTOR_OPERATION_LOCK_KEY, token)


def _ensure_motion_allowed() -> None:
    state = get_safety_trip_state()
    if not state.active:
        return
    raise RuntimeError(
        "Movimiento bloqueado por safety trip activo "
        f"(reason={state.reason} source={state.source} tripped_at={state.tripped_at})."
    )


def _print_sensor_line(
    *,
    guard: _GuardGPIOReader | None,
    gpio_values: tuple[int, int] | None,
    encoder_reading: EncoderReading | None,
    label: str,
) -> None:
    if gpio_values is None and encoder_reading is None:
        return
    print(
        _format_feedback_line(
            guard=guard,
            gpio_values=gpio_values,
            encoder_reading=encoder_reading,
            label=label,
        )
    )


def _backward_guard_triggered(gpio_a: int, gpio_b: int) -> bool:
    return bool(gpio_a or gpio_b)


@dataclass(frozen=True)
class _DirectMotionResult:
    stop_reason: str
    actual_duration: float
    guard_values: tuple[int, int] | None
    encoder_reading: EncoderReading | None


@dataclass(frozen=True)
class _CalibrationSequenceResult:
    home_raw_angle: int
    home_set_at: str
    requested_turns: float
    park_total_deg: float
    backward_stop_reason: str


def _run_direct_motion_with_feedback(
    *,
    controller,
    direction: int,
    speed: float,
    duration: float,
    guard: _GuardGPIOReader | None,
    stop_condition: Callable[[int, int], bool],
    inactive_values: tuple[int, int],
    poll_interval: float,
    encoder: AS5600Encoder | None,
    encoder_print_sec: float,
    initial_guard_values: tuple[int, int] | None = None,
    initial_encoder_reading: EncoderReading | None = None,
    target_total_deg: float | None = None,
    target_tolerance_deg: float = 0.0,
    initial_label: str = "Sensores iniciales",
    progress_label: str = "Sensores",
    final_label: str = "Sensores finales (motor apagado)",
) -> _DirectMotionResult:
    latest_guard_values = initial_guard_values
    latest_encoder_reading = initial_encoder_reading
    if latest_guard_values is None:
        latest_guard_values = _read_guard_feedback(
            guard,
            inactive_values=inactive_values,
            error_prefix="Error leyendo GPIO guard inicial",
        )
    if latest_encoder_reading is None:
        latest_encoder_reading = _read_encoder_feedback(
            encoder,
            error_prefix="Error leyendo encoder AS5600 inicial",
        )
    _print_sensor_line(
        guard=guard,
        gpio_values=latest_guard_values,
        encoder_reading=latest_encoder_reading,
        label=initial_label,
    )

    if duration <= 0.0:
        return _DirectMotionResult(
            stop_reason="timeout",
            actual_duration=0.0,
            guard_values=latest_guard_values,
            encoder_reading=latest_encoder_reading,
        )

    if guard is not None and latest_guard_values is not None:
        gpio_a, gpio_b = latest_guard_values
        if stop_condition(gpio_a, gpio_b):
            _print_sensor_line(
                guard=guard,
                gpio_values=latest_guard_values,
                encoder_reading=latest_encoder_reading,
                label=final_label,
            )
            return _DirectMotionResult(
                stop_reason="guard",
                actual_duration=0.0,
                guard_values=latest_guard_values,
                encoder_reading=latest_encoder_reading,
            )

    if target_total_deg is not None and _target_reached(
        latest_encoder_reading,
        target_total_deg=target_total_deg,
        tolerance_deg=target_tolerance_deg,
    ):
        _print_sensor_line(
            guard=guard,
            gpio_values=latest_guard_values,
            encoder_reading=latest_encoder_reading,
            label=final_label,
        )
        return _DirectMotionResult(
            stop_reason="target",
            actual_duration=0.0,
            guard_values=latest_guard_values,
            encoder_reading=latest_encoder_reading,
        )

    start = time.monotonic()
    controller.drive(direction=direction, speed=speed)
    stop_reason = "timeout"
    next_guard_poll = start
    next_encoder_print = start + encoder_print_sec if encoder is not None else None
    try:
        while True:
            _ensure_motion_allowed()

            now = time.monotonic()
            elapsed = now - start
            remaining = duration - elapsed
            if remaining <= 0:
                break

            polled_guard = False
            sampled_encoder = False

            if guard is not None and now >= next_guard_poll:
                latest_guard_values = _read_guard_feedback(
                    guard,
                    inactive_values=inactive_values,
                    error_prefix="Error leyendo GPIO guard",
                )
                polled_guard = True
                gpio_a, gpio_b = latest_guard_values
                if stop_condition(gpio_a, gpio_b):
                    stop_reason = "guard"
                    break
                next_guard_poll = now + poll_interval

            if encoder is not None and next_encoder_print is not None and now >= next_encoder_print:
                latest_encoder_reading = _read_encoder_feedback(
                    encoder,
                    error_prefix="Error leyendo encoder AS5600",
                )
                if latest_encoder_reading is None:
                    stop_reason = "encoder_error"
                    break
                sampled_encoder = True
                if target_total_deg is not None and _target_reached(
                    latest_encoder_reading,
                    target_total_deg=target_total_deg,
                    tolerance_deg=target_tolerance_deg,
                ):
                    stop_reason = "target"
                    break
                next_encoder_print = now + encoder_print_sec

            if sampled_encoder or (polled_guard and encoder is None):
                _print_sensor_line(
                    guard=guard,
                    gpio_values=latest_guard_values,
                    encoder_reading=latest_encoder_reading,
                    label=progress_label,
                )

            now = time.monotonic()
            elapsed = now - start
            remaining = duration - elapsed
            if remaining <= 0:
                break

            sleep_for = remaining
            if guard is not None:
                sleep_for = min(sleep_for, max(0.0, next_guard_poll - now))
            if next_encoder_print is not None:
                sleep_for = min(sleep_for, max(0.0, next_encoder_print - now))
            time.sleep(max(0.01, sleep_for))
    finally:
        controller.stop()
        time.sleep(DEFAULT_FINAL_SENSOR_SETTLE_SEC)

    final_guard_values = _read_guard_feedback(
        guard,
        inactive_values=inactive_values,
        error_prefix="Error leyendo GPIO guard final",
    )
    final_encoder_reading = _read_encoder_feedback(
        encoder,
        error_prefix="Error leyendo encoder AS5600 final",
    )
    _print_sensor_line(
        guard=guard,
        gpio_values=final_guard_values,
        encoder_reading=final_encoder_reading,
        label=final_label,
    )
    return _DirectMotionResult(
        stop_reason=stop_reason,
        actual_duration=max(0.0, min(duration, time.monotonic() - start)),
        guard_values=final_guard_values if final_guard_values is not None else latest_guard_values,
        encoder_reading=final_encoder_reading if final_encoder_reading is not None else latest_encoder_reading,
    )


def _wait_with_feedback(
    duration: float,
    *,
    poll_interval: float,
    guard: _GuardGPIOReader | None,
    allow_key: bool,
    stop_condition: Callable[[int, int], bool],
    inactive_values: tuple[int, int],
    encoder: AS5600Encoder | None,
    encoder_print_sec: float,
    initial_guard_values: tuple[int, int] | None = None,
    initial_encoder_reading: EncoderReading | None = None,
) -> str:
    start = time.monotonic()
    allow_key = bool(allow_key and sys.stdin.isatty() and termios is not None)
    raw_terminal = _RawTerminal() if allow_key else nullcontext()
    latest_guard_values = initial_guard_values
    latest_encoder_reading = initial_encoder_reading
    next_guard_poll = start + poll_interval if guard is not None and initial_guard_values is not None else start
    next_encoder_print = (start + encoder_print_sec) if encoder is not None else None
    active_encoder = encoder
    if allow_key:
        print("Presiona cualquier tecla para detener y salir antes de tiempo.")
    with raw_terminal:
        while True:
            if allow_key and _key_available():
                _ = sys.stdin.read(1)
                return "aborted"

            now = time.monotonic()
            elapsed = now - start
            remaining = duration - elapsed
            if remaining <= 0:
                return "completed"

            polled_guard = False
            sampled_encoder = False

            if guard is not None and now >= next_guard_poll:
                latest_guard_values = _read_guard_feedback(
                    guard,
                    inactive_values=inactive_values,
                    error_prefix="Error leyendo GPIO guard",
                )
                gpio_a, gpio_b = latest_guard_values
                polled_guard = True
                if stop_condition(gpio_a, gpio_b):
                    return "gpio"
                next_guard_poll = now + poll_interval

            if active_encoder is not None and next_encoder_print is not None and now >= next_encoder_print:
                latest_encoder_reading = _read_encoder_feedback(
                    active_encoder,
                    error_prefix="Error leyendo encoder AS5600",
                )
                if latest_encoder_reading is None:
                    print("Se desactiva el monitoreo del encoder.")
                    try:
                        active_encoder.close()
                    except Exception:
                        pass
                    active_encoder = None
                    next_encoder_print = None
                else:
                    sampled_encoder = True
                    next_encoder_print = now + encoder_print_sec

            if sampled_encoder or (polled_guard and active_encoder is None):
                print(
                    _format_feedback_line(
                        guard=guard,
                        gpio_values=latest_guard_values,
                        encoder_reading=latest_encoder_reading,
                        label="Sensores",
                    )
                )

            now = time.monotonic()
            elapsed = now - start
            remaining = duration - elapsed
            if remaining <= 0:
                return "completed"

            sleep_for = remaining
            if guard is not None:
                sleep_for = min(sleep_for, max(0.0, next_guard_poll - now))
            if next_encoder_print is not None:
                sleep_for = min(sleep_for, max(0.0, next_encoder_print - now))
            if allow_key:
                sleep_for = min(sleep_for, 0.05)
            time.sleep(max(0.01, sleep_for))


def _run_calibration_sequence(
    *,
    requested_turns: float | None,
    timeout_sec: float,
    encoder_bus: int,
    encoder_address: int,
    encoder_print_sec: float,
    prompt_for_turns: bool,
) -> _CalibrationSequenceResult:
    _ensure_motion_allowed()
    controller = _get_controller()
    encoder = _try_open_encoder(bus_number=encoder_bus, address=encoder_address)
    if encoder is None:
        raise RuntimeError("El encoder AS5600 es obligatorio para calibrar.")

    forward_guard = _try_open_guard_reader()
    if forward_guard is None:
        encoder.close()
        raise RuntimeError("El GPIO guard de avance es obligatorio para calibrar el punto cero.")

    backward_guard: _GuardGPIOReader | None = None
    try:
        print(
            f"Calibracion | velocidad={DEFAULT_CALIBRATION_SPEED:.2f} | timeout por etapa={timeout_sec:.2f}s"
        )
        home_result = _run_direct_motion_with_feedback(
            controller=controller,
            direction=1,
            speed=DEFAULT_CALIBRATION_SPEED,
            duration=timeout_sec,
            guard=forward_guard,
            stop_condition=lambda gpio_a, gpio_b: bool(gpio_a or gpio_b),
            inactive_values=(0, 0),
            poll_interval=_motor_guard_poll_setting(),
            encoder=encoder,
            encoder_print_sec=encoder_print_sec,
            initial_label="Sensores iniciales (buscando cero)",
            progress_label="Sensores",
            final_label="Sensores finales (cero detectado)",
        )
        if home_result.stop_reason != "guard":
            raise RuntimeError(
                "No se detectó el switch de referencia durante la calibración "
                f"(resultado={home_result.stop_reason})."
            )
        if home_result.encoder_reading is None:
            raise RuntimeError("No se pudo leer el encoder al fijar el nuevo cero.")

        home_raw_angle = int(home_result.encoder_reading.raw_angle)
        home_set_at = dt.datetime.now(dt.timezone.utc).isoformat()
        zero_reading = encoder.reset_reference(raw_angle=home_raw_angle)
        print(
            "Nuevo cero mecanico configurado | "
            f"raw={home_raw_angle:4d} | "
            f"angulo absoluto={home_result.encoder_reading.raw_angle * 360.0 / 4096.0:7.2f} deg"
        )

        if requested_turns is None and prompt_for_turns:
            requested_turns = _prompt_turns()
        if requested_turns is None:
            raise RuntimeError("No se recibió el número de vueltas para calibración.")

        target_total_deg = turns_to_total_degrees(requested_turns)
        if target_total_deg <= encoder_tolerance_deg():
            save_motor_calibration(
                home_raw_angle=home_raw_angle,
                requested_turns=requested_turns,
                park_total_deg=0.0,
                home_set_at=home_set_at,
            )
            print("Posicion de parqueo configurada sin retroceso (0 vueltas).")
            return _CalibrationSequenceResult(
                home_raw_angle=home_raw_angle,
                home_set_at=home_set_at,
                requested_turns=float(requested_turns),
                park_total_deg=0.0,
                backward_stop_reason="target",
            )

        backward_guard = _try_open_backward_guard_reader()
        backward_result = _run_direct_motion_with_feedback(
            controller=controller,
            direction=-1,
            speed=DEFAULT_CALIBRATION_SPEED,
            duration=timeout_sec,
            guard=backward_guard,
            stop_condition=_backward_guard_triggered,
            inactive_values=BACKWARD_GUARD_INACTIVE_VALUES,
            poll_interval=_backward_guard_poll_setting(),
            encoder=encoder,
            encoder_print_sec=encoder_print_sec,
            initial_encoder_reading=zero_reading,
            target_total_deg=target_total_deg,
            target_tolerance_deg=encoder_tolerance_deg(),
            initial_label="Sensores iniciales (bajando a parqueo)",
            progress_label="Sensores",
            final_label="Sensores finales (parqueo)",
        )
        if backward_result.stop_reason not in {"target", "guard"}:
            raise RuntimeError(
                "La calibración no pudo completar el retroceso "
                f"(resultado={backward_result.stop_reason})."
            )
        if backward_result.encoder_reading is None:
            raise RuntimeError("No se pudo leer el encoder al terminar el retroceso.")

        park_total_deg = float(backward_result.encoder_reading.total_angle)
        save_motor_calibration(
            home_raw_angle=home_raw_angle,
            requested_turns=requested_turns,
            park_total_deg=park_total_deg,
            home_set_at=home_set_at,
        )
        print(
            "Calibracion guardada en runtime.json | "
            f"vueltas solicitadas={requested_turns:.4f} | "
            f"angulo parqueo={park_total_deg:10.2f} deg | "
            f"resultado retroceso={backward_result.stop_reason}"
        )
        return _CalibrationSequenceResult(
            home_raw_angle=home_raw_angle,
            home_set_at=home_set_at,
            requested_turns=float(requested_turns),
            park_total_deg=park_total_deg,
            backward_stop_reason=backward_result.stop_reason,
        )
    finally:
        try:
            controller.stop()
        finally:
            if backward_guard is not None:
                backward_guard.close()
            forward_guard.close()
            encoder.close()
            _release_controller()


def _run_manual_calibration(args: argparse.Namespace) -> int:
    if args.no_encoder:
        print("Error: el modo calibration requiere encoder.")
        return 2
    if args.calibration_turns is not None and args.calibration_turns < 0.0:
        print("Error: --calibration-turns debe ser mayor o igual a 0.")
        return 2

    timeout_sec = _calibration_timeout(args.duration)
    try:
        _validate_inputs(
            DEFAULT_CALIBRATION_SPEED,
            timeout_sec,
            encoder_print_sec=args.encoder_print_sec,
            encoder_bus=args.encoder_bus,
            encoder_address=args.encoder_address,
        )
    except ValueError as exc:
        print(f"Error: {exc}")
        return 2

    lock_token = uuid.uuid4().hex
    if not _acquire_motor_operation_lock(lock_token):
        print("Motor ocupado. No se puede iniciar la calibracion en este momento.")
        return 1
    try:
        _run_calibration_sequence(
            requested_turns=args.calibration_turns,
            timeout_sec=timeout_sec,
            encoder_bus=args.encoder_bus,
            encoder_address=args.encoder_address,
            encoder_print_sec=args.encoder_print_sec,
            prompt_for_turns=args.calibration_turns is None,
        )
        return 0
    except KeyboardInterrupt:
        _release_controller()
        print("Calibracion interrumpida. Motor apagado.")
        return 130
    except Exception as exc:
        _release_controller()
        print(f"Error durante la calibracion: {exc}")
        return 1
    finally:
        _release_motor_operation_lock(lock_token)
def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Prueba interactiva del motor con monitoreo de encoder AS5600 "
            "(adelante/atras, velocidad, duracion)."
        )
    )
    parser.add_argument("-d", "--direction", help="adelante | atras | forward | backward")
    parser.add_argument("-s", "--speed", type=float, help="Velocidad PWM (0.0 - 1.0)")
    parser.add_argument("-t", "--duration", type=float, help="Duracion en segundos (> 0)")
    parser.add_argument(
        "--guard-poll-sec",
        dest="guard_poll_sec",
        type=float,
        help=(
            "Intervalo de sondeo del GPIO guard (s). "
            "Default: CAPTURE_MOTOR_GUARD_POLL_SEC o "
            "CAPTURE_MOTOR_BACKWARD_GUARD_POLL_SEC segun direccion"
        ),
    )
    parser.add_argument("--no-key", action="store_true", help="Desactiva salida por tecla.")
    parser.add_argument(
        "--no-encoder",
        action="store_true",
        help="Desactiva la lectura e impresion del encoder AS5600.",
    )
    parser.add_argument(
        "--encoder-print-sec",
        type=float,
        default=DEFAULT_ENCODER_PRINT_SEC,
        help=f"Intervalo de impresion del encoder en segundos (default: {DEFAULT_ENCODER_PRINT_SEC}).",
    )
    parser.add_argument(
        "--encoder-bus",
        type=int,
        default=DEFAULT_ENCODER_BUS,
        help=f"Bus I2C del encoder AS5600 (default: {DEFAULT_ENCODER_BUS}).",
    )
    parser.add_argument(
        "--encoder-address",
        type=_parse_i2c_address,
        default=DEFAULT_ENCODER_ADDRESS,
        help=f"Direccion I2C del encoder AS5600 (default: 0x{DEFAULT_ENCODER_ADDRESS:02X}).",
    )
    parser.add_argument(
        "--calibration",
        action="store_true",
        help="Entra en modo de calibracion manual del cero y parqueo.",
    )
    parser.add_argument(
        "--calibration-turns",
        type=float,
        help="Numero de vueltas a retroceder durante la calibracion manual. Si no se indica, se pide por terminal.",
    )
    args = parser.parse_args()

    if args.calibration:
        return _run_manual_calibration(args)

    default_speed = float(MOTOR_CONFIG["defaults"].get("speed", 0.8))
    default_duration = float(MOTOR_CONFIG["defaults"].get("duration", 2.0))

    direction = _parse_direction(args.direction) if args.direction else None
    if direction is None:
        direction = _prompt_direction()

    speed = args.speed if args.speed is not None else _prompt_float(
        "Velocidad (0-1)", default_speed, 0.0, 1.0
    )
    duration = args.duration if args.duration is not None else _prompt_float(
        "Duracion (segundos)", default_duration, 0.01, 10_000.0
    )

    try:
        speed, duration = _validate_inputs(
            speed,
            duration,
            encoder_print_sec=args.encoder_print_sec,
            encoder_bus=args.encoder_bus,
            encoder_address=args.encoder_address,
        )
    except ValueError as exc:
        print(f"Error: {exc}")
        return 2

    try:
        controller = _get_controller()
    except Exception as exc:
        print(f"No se pudo inicializar el motor: {exc}")
        return 1

    try:
        direction_label = "adelante" if direction > 0 else "atras"
        print(
            f"Motor {direction_label} | velocidad={speed:.2f} | duracion={duration:.2f}s"
        )
        poll_interval = _resolve_guard_poll(args.guard_poll_sec, direction=direction)

        guard = _try_open_guard_reader() if direction > 0 else _try_open_backward_guard_reader()
        encoder = None if args.no_encoder else _try_open_encoder(
            bus_number=args.encoder_bus,
            address=args.encoder_address,
        )
        initial_encoder_reading = None
        initial_guard_values = None
        guard_pins = (guard.gpio_a, guard.gpio_b) if guard is not None else None
        if direction > 0:
            stop_condition = lambda gpio_a, gpio_b: bool(gpio_a or gpio_b)
            inactive_values = (0, 0)
        else:
            stop_condition = _backward_guard_triggered
            inactive_values = BACKWARD_GUARD_INACTIVE_VALUES

        if encoder is not None:
            initial_encoder_reading = _read_encoder_feedback(
                encoder,
                error_prefix="Error leyendo encoder AS5600 inicial",
            )
            if initial_encoder_reading is None:
                print("Se desactiva el monitoreo del encoder.")
                encoder.close()
                encoder = None

        controller.drive(direction=direction, speed=speed)
        initial_guard_values = _read_guard_feedback(
            guard,
            inactive_values=inactive_values,
            error_prefix="Error leyendo GPIO guard inicial",
        )
        if initial_guard_values is not None or initial_encoder_reading is not None:
            print(
                _format_feedback_line(
                    guard=guard,
                    gpio_values=initial_guard_values,
                    encoder_reading=initial_encoder_reading,
                    label="Sensores iniciales",
                )
            )
        try:
            outcome = _wait_with_feedback(
                duration,
                poll_interval=poll_interval,
                guard=guard,
                allow_key=not args.no_key,
                stop_condition=stop_condition,
                inactive_values=inactive_values,
                encoder=encoder,
                encoder_print_sec=args.encoder_print_sec,
                initial_guard_values=initial_guard_values,
                initial_encoder_reading=initial_encoder_reading,
            )
            controller.stop()
            time.sleep(DEFAULT_FINAL_SENSOR_SETTLE_SEC)
            final_guard_values = _read_guard_feedback(
                guard,
                inactive_values=inactive_values,
                error_prefix="Error leyendo GPIO guard final",
            )
            final_encoder_reading = _read_encoder_feedback(
                encoder,
                error_prefix="Error leyendo encoder AS5600 final",
            )
            if final_guard_values is not None or final_encoder_reading is not None:
                print(
                    _format_feedback_line(
                        guard=guard,
                        gpio_values=final_guard_values,
                        encoder_reading=final_encoder_reading,
                        label="Sensores finales (motor apagado)",
                    )
                )
        finally:
            if encoder is not None:
                encoder.close()
            if guard is not None:
                guard.close()
        if outcome == "gpio":
            if guard_pins is None:
                print("GPIO guard activo. Motor apagado.")
            else:
                print(
                    f"GPIO guard activo (GPIO {guard_pins[0]} o {guard_pins[1]}). Motor apagado."
                )
        elif outcome == "aborted":
            print("Detenido por tecla. Motor apagado.")
        else:
            print("Tiempo cumplido. Motor apagado.")
        return 0
    except KeyboardInterrupt:
        controller.stop()
        print("Interrumpido por el usuario. Motor apagado.")
        return 130
    except Exception as exc:
        controller.stop()
        print(f"Error durante la ejecucion: {exc}")
        return 1
    finally:
        _release_controller()


if __name__ == "__main__":
    raise SystemExit(main())
