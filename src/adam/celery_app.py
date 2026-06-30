"""Celery application and beat schedule for Adam."""
from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

from celery import Celery
from dotenv import load_dotenv


def _load_env_file() -> None:
    """Permite ejecutar celery -A ... con la configuración de .env sin comandos extra."""
    project_root = Path(__file__).resolve().parents[2]
    env_path = project_root / ".env"
    if env_path.is_file():
        load_dotenv(dotenv_path=env_path)

 
_load_env_file()

DEFAULT_BROKER = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
DEFAULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", DEFAULT_BROKER)
DEFAULT_TZ = os.getenv("CELERY_TIMEZONE", "UTC")
CAPTURE_SCHEDULER_TICK_SEC = int(os.getenv("CAPTURE_SCHEDULER_TICK_SEC", "10"))
XBEE_RETRY_SWEEP_SEC = int(os.getenv("ARU_XBEE_RETRY_SWEEP_SEC", "180"))
ALARM_RETRY_SWEEP_SEC = int(
    os.getenv("ARU_XBEE_ALARM_RETRY_SWEEP_SEC", str(XBEE_RETRY_SWEEP_SEC))
)
XBEE_AGENT_ENABLED = os.getenv("ARU_XBEE_AGENT_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def create_celery_app() -> Celery:
    app = Celery(
        "adam",
        broker=DEFAULT_BROKER,
        backend=DEFAULT_BACKEND,
        include=["adam.tasks"],
    )
    app.conf.timezone = DEFAULT_TZ
    app.conf.beat_schedule = {
        "capture-tick": {
            "task": "adam.tasks.capture.capture_tick",
            "schedule": timedelta(seconds=CAPTURE_SCHEDULER_TICK_SEC),
        },
    }
    if XBEE_RETRY_SWEEP_SEC > 0 and not XBEE_AGENT_ENABLED:
        app.conf.beat_schedule["xbee-retry-pending-captures"] = {
            "task": "adam.tasks.xbee.enqueue_pending_image_captures",
            "schedule": timedelta(seconds=XBEE_RETRY_SWEEP_SEC),
        }
    if ALARM_RETRY_SWEEP_SEC > 0 and not XBEE_AGENT_ENABLED:
        app.conf.beat_schedule["xbee-retry-pending-alarms"] = {
            "task": "adam.tasks.xbee.enqueue_pending_alarms",
            "schedule": timedelta(seconds=ALARM_RETRY_SWEEP_SEC),
        }
    return app


celery_app = create_celery_app()

__all__ = ["celery_app"]
