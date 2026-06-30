"""Celery tasks to register alarms and dispatch them via XBee."""
from __future__ import annotations

import datetime as dt
import logging
import os
from typing import Any
from uuid import UUID

from celery import shared_task

from adam.db import models
from adam.db.repositories import AlarmRepository
from adam.db.schemas import AlarmCreate
from adam.db.session import SessionLocal, ensure_db_initialized
from adam.tasks.capture import _resolve_device_id, _resolve_firmware_version
from adam.tasks.xbee import send_alarm
from adam.xbee.config import xbee_alarm_enabled

logger = logging.getLogger(__name__)


def _normalize_project(value: str | None) -> str:
    project = (value or "adam").strip()
    return project or "adam"


def _parse_alarm_at(value: str | dt.datetime | None) -> dt.datetime:
    if not value:
        return dt.datetime.now(dt.timezone.utc)
    if isinstance(value, dt.datetime):
        parsed = value
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        logger.warning("alarm_at inválido %r. Usando hora actual.", value)
        return dt.datetime.now(dt.timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def _coerce_metadata(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    logger.warning("alarm_metadata inválida (type=%s). Se omite.", type(value).__name__)
    return None


def _update_alarm_dispatch_state(
    alarm_id: UUID,
    *,
    status: str,
    task_id: str | None = None,
    error: str | None = None,
) -> None:
    ensure_db_initialized()
    session = SessionLocal()
    try:
        alarm = session.get(models.Alarm, alarm_id)
        if alarm is None:
            return
        should_update = alarm.xbee_status is None
        if should_update:
            alarm.xbee_status = status
            alarm.xbee_confirmed = False
            if status in {"pending", "disabled"}:
                alarm.xbee_sent_at = None
            alarm.xbee_last_error = error
        if task_id is not None and not alarm.xbee_last_task_id:
            alarm.xbee_last_task_id = task_id
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("No se pudo actualizar estado XBee en DB (alarm_id=%s)", alarm_id)
    finally:
        session.close()


@shared_task(name="adam.tasks.alarms.raise_alarm", bind=True)
def raise_alarm(
    self,
    description: str,
    *,
    alarm_at: str | dt.datetime | None = None,
    metadata: dict[str, Any] | None = None,
    project: str | None = None,
) -> str:
    """Create an alarm record and enqueue XBee dispatch when enabled."""
    ensure_db_initialized()
    description = (description or "").strip()
    if not description:
        raise ValueError("description es obligatorio para la alarma")

    alarm_time = _parse_alarm_at(alarm_at)
    alarm_metadata = _coerce_metadata(metadata)
    project_value = _normalize_project(project)
    device_id = _resolve_device_id()
    firmware_version = _resolve_firmware_version()

    session = SessionLocal()
    repository = AlarmRepository(session)
    try:
        record = repository.create(
            AlarmCreate(
                description=description,
                alarm_at=alarm_time,
                project=project_value,
                alarm_metadata=alarm_metadata,
                device_id=device_id,
                firmware_version=firmware_version,
            )
        )
    except Exception:
        session.rollback()
        logger.exception("No se pudo crear alarma en la base de datos")
        raise
    finally:
        session.close()

    xbee_agent_enabled = os.getenv("ARU_XBEE_AGENT_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}
    if xbee_alarm_enabled():
        if xbee_agent_enabled:
            _update_alarm_dispatch_state(record.id, status="pending")
        else:
            try:
                result = send_alarm.delay(str(record.id))
                _update_alarm_dispatch_state(
                    record.id,
                    status="pending",
                    task_id=getattr(result, "id", None),
                )
            except Exception as exc:
                logger.exception("No se pudo despachar alarma por XBee (alarm_id=%s)", record.id)
                _update_alarm_dispatch_state(record.id, status="failed", error=str(exc))
    else:
        _update_alarm_dispatch_state(record.id, status="disabled")

    return str(record.id)
