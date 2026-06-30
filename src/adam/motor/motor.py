import asyncio
import logging
from copy import deepcopy
from threading import Lock
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

try:
    from gpiozero import PWMOutputDevice, DigitalOutputDevice
except Exception as exc:  # pragma: no cover - hardware dependency
    DigitalOutputDevice = None
    PWMOutputDevice = None
    GPIO_IMPORT_ERROR = exc
else:
    GPIO_IMPORT_ERROR = None

from adam.config_loader import load_yaml_config, merge_nested_dict
from adam.safety import get_safety_trip_state

logger = logging.getLogger(__name__)

DEFAULT_CONFIG = {
    "pins": {
        "forward": 12,  #RPWM
        "backward": 13,  #LPWM
        
    },
    "pwm": {
        "frequency": 1000,
    },
    "defaults": {
        "speed": 0.8,
        "duration": 2.0,
    },
}

_user_config = load_yaml_config("motor/motor.yaml") or {}
MOTOR_CONFIG = (
    merge_nested_dict(deepcopy(DEFAULT_CONFIG), _user_config)
    if _user_config
    else DEFAULT_CONFIG
)


class MotorCommand(BaseModel):
    speed: float = Field(
        default=MOTOR_CONFIG["defaults"].get("speed", 0.8),
        ge=0.0,
        le=1.0,
        description="Valor PWM normalizado (0-1).",
    )
    duration: float = Field(
        default=MOTOR_CONFIG["defaults"].get("duration", 2.0),
        gt=0.0,
        le=60.0,
        description="Tiempo máximo en segundos antes de detener el motor.",
    )


class MotorController:
    """Encapsula el control del motor y protege el acceso con un lock."""

    def __init__(self, config: dict):
        if GPIO_IMPORT_ERROR:
            raise RuntimeError(f"No se pudo importar gpiozero: {GPIO_IMPORT_ERROR}")

        pins = config["pins"]
        pwm_cfg = config["pwm"]

        self._forward = DigitalOutputDevice(pins["forward"], initial_value=False)
        self._backward = DigitalOutputDevice(pins["backward"], initial_value=False)
        self._pwm = PWMOutputDevice(
            pins["pwm"],
            frequency=pwm_cfg.get("frequency", 1000),
            initial_value=0.0,
        )

        self._lock = Lock()
        self._closed = False

    def _stop_locked(self) -> None:
        self._forward.off()
        self._backward.off()
        

    def drive(self, direction: int, speed: float) -> float:
        """Controla el motor en la dirección indicada con el duty cycle dado."""
        speed = max(0.0, min(speed, 1.0))

        with self._lock:
            if self._closed:
                raise RuntimeError("El controlador de motor está cerrado.")
            if direction > 0:
                self._forward.on()
                self._backward.off()
            elif direction < 0:
                self._forward.off()
                self._backward.on()
            else:
                self._stop_locked()
                return 0.0

            
            return speed

    def stop(self) -> None:
        """Detiene el motor."""
        with self._lock:
            if self._closed:
                return
            self._stop_locked()

    def close(self) -> None:
        """Libera los GPIO/PWM asociados al controlador."""
        with self._lock:
            if self._closed:
                return
            close_errors: list[Exception] = []
            try:
                self._stop_locked()
            except Exception as exc:  # pragma: no cover - hardware dependency
                close_errors.append(exc)
            for device in ( self._forward, self._backward):
                try:
                    device.close()
                except Exception as exc:  # pragma: no cover - hardware dependency
                    close_errors.append(exc)
            self._closed = True
            if close_errors:
                raise RuntimeError(
                    "; ".join(str(exc) for exc in close_errors if str(exc))
                    or "No se pudo cerrar el controlador de motor."
                )


_controller: Optional[MotorController] = None
_controller_lock = Lock()
_stop_token = 0
_stop_token_lock = Lock()


def _get_controller() -> MotorController:
    global _controller

    with _controller_lock:
        if _controller is not None:
            return _controller

    try:
        controller = MotorController(MOTOR_CONFIG)
        logger.info("Controlador de motor inicializado con config %s", MOTOR_CONFIG)
    except Exception as exc:  # pragma: no cover - hardware dependency
        logger.error("No se pudo inicializar el controlador de motor: %s", exc)
        raise

    with _controller_lock:
        if _controller is None:
            _controller = controller
            return _controller

    try:
        controller.close()
    except Exception as exc:  # pragma: no cover - hardware dependency
        logger.warning("No se pudo cerrar un controlador de motor duplicado: %s", exc)
    with _controller_lock:
        assert _controller is not None
        return _controller


def _release_controller() -> None:
    global _controller

    with _controller_lock:
        controller = _controller
        _controller = None

    if controller is None:
        return

    try:
        controller.close()
        logger.info("Controlador de motor liberado.")
    except Exception as exc:  # pragma: no cover - hardware dependency
        logger.warning("No se pudo liberar el controlador de motor: %s", exc)


router = APIRouter(prefix="/api/motor", tags=["motor"])


def _ensure_motion_allowed() -> None:
    state = get_safety_trip_state()
    if not state.active:
        return
    raise HTTPException(
        status_code=423,
        detail={
            "message": "Movimiento bloqueado por safety trip activo.",
            "reason": state.reason,
            "source": state.source,
            "tripped_at": state.tripped_at,
        },
    )


def _next_stop_token() -> int:
    global _stop_token
    with _stop_token_lock:
        _stop_token += 1
        return _stop_token


def _current_stop_token() -> int:
    with _stop_token_lock:
        return _stop_token


def _schedule_auto_stop(delay: float, token: int) -> None:
    """Programa la detención del motor después de `delay` segundos."""

    async def _stop_task():
        await asyncio.sleep(delay)
        if token != _current_stop_token():
            return
        try:
            controller = _get_controller()
            controller.stop()
            logger.info("Motor detenido automáticamente tras %.2fs", delay)
        except Exception as exc:  # pragma: no cover - hardware dependency
            logger.error("No se pudo detener el motor automáticamente: %s", exc)
        finally:
            _release_controller()

    asyncio.create_task(_stop_task())







@router.post("/forward")
async def motor_forward(command: MotorCommand):
    """Activa el motor en sentido adelante."""
    try:
        _ensure_motion_allowed()
        controller = _get_controller()
        token = _next_stop_token()
        speed = controller.drive(direction=1, speed=command.speed)
        _schedule_auto_stop(command.duration, token)
        return {
            "status": "running",
            "direction": "forward",
            "speed": speed,
            "duration": command.duration,
        }
    except HTTPException:
        raise
    except Exception as exc:
        _release_controller()
        logger.exception("Error activando motor adelante: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/backward")
async def motor_backward(command: MotorCommand):
    """Activa el motor en sentido atrás."""
    try:
        _ensure_motion_allowed()
        controller = _get_controller()
        token = _next_stop_token()
        speed = controller.drive(direction=-1, speed=command.speed)
        _schedule_auto_stop(command.duration, token)
        return {
            "status": "running",
            "direction": "backward",
            "speed": speed,
            "duration": command.duration,
        }
    except HTTPException:
        raise
    except Exception as exc:
        _release_controller()
        logger.exception("Error activando motor atrás: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/stop")
async def motor_stop():
    """Detiene el motor inmediatamente."""
    try:
        controller = _get_controller()
        _next_stop_token()
        controller.stop()
        return {"status": "stopped"}
    except Exception as exc:
        logger.exception("Error deteniendo motor: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    finally:
        _release_controller()
