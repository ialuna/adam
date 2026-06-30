from __future__ import annotations

import json
import logging
import os
import time
import datetime as dt
from uuid import UUID, uuid4
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from sqlalchemy import and_, or_, select

from adam.db import models
from adam.db.session import SessionLocal, ensure_db_initialized
from adam.runtime_config import apply_runtime_updates
from adam.tasks.capture import capture_tick
from adam.tasks import xbee as xbee_tasks
from adam.xbee.config import get_effective_xbee_config, xbee_alarm_enabled, xbee_capture_enabled
from adam.xbee.sender import XBeeSender, XBeeSettings, detect_host_mac, normalize_mac

logger = logging.getLogger(__name__)


def _load_env_file() -> None:
    project_root = Path(__file__).resolve().parents[2]
    env_path = project_root / ".env"
    if env_path.is_file():
        load_dotenv(dotenv_path=env_path)


def _parse_json_line(line: str) -> dict[str, Any] | None:
    if not line:
        return None
    cleaned = line.strip()
    if not cleaned.startswith("{"):
        return None
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _handle_config_update(
    payload: dict[str, Any],
    *,
    sender: XBeeSender,
    device_mac: str,
) -> None:
    data = payload.get("data") or {}
    if not isinstance(data, dict):
        data = {}
    update_id = data.get("id")
    params = data.get("params") or {}
    if not isinstance(params, dict):
        params = {}

    logger.info("config_update recibido: id=%s params=%s", update_id, list(params.keys()))
    applied, errors = apply_runtime_updates(params)
    if applied:
        status = "applied"
    else:
        status = "rejected"
    ack = {
        "id": update_id,
        "status": status,
        "errors": errors,
        "applied": applied,
    }
    msg_id = update_id
    if msg_id is None or (isinstance(msg_id, str) and msg_id.strip() == ""):
        msg_id = f"config_update_ack:{uuid4().hex}"
    sender.send_message(device_mac=device_mac, msg_type="config_update_ack", data=ack, msg_id=msg_id)
    logger.info("config_update_ack enviado: id=%s status=%s", update_id, status)
    if applied:
        try:
            capture_tick.delay(reason="config_update")
        except Exception:
            logger.exception("No se pudo disparar capture_tick tras config_update")


def _process_inbound(sender: XBeeSender, device_mac: str, timeout: float) -> bool:
    line = sender.read_line(timeout=timeout)
    if not line:
        return False
    payload = _parse_json_line(line)
    if payload is None:
        return True
    msg_type = str(payload.get("type") or "").strip().lower()
    if msg_type == "config_update":
        _handle_config_update(payload, sender=sender, device_mac=device_mac)
    return True


def _parse_int(value: str | None, default: int) -> int:
    if value is None or value.strip() == "":
        return int(default)
    try:
        return int(value, 10)
    except ValueError:
        return int(default)


def _next_pending_capture_id() -> str | None:
    ensure_db_initialized()
    if not xbee_capture_enabled():
        return None
    max_attempts = xbee_tasks._image_max_attempts()
    batch_size = _parse_int(os.getenv("ARU_XBEE_RETRY_SWEEP_BATCH", "1"), 1)
    batch_size = max(1, min(50, batch_size))
    stale_sending_sec = _parse_int(os.getenv("ARU_XBEE_SENDING_STALE_SEC", "600"), 600)
    stale_sending_sec = max(xbee_tasks._IMAGE_RETRY_DELAY_SEC, stale_sending_sec)

    now = xbee_tasks._utc_now()
    pending_cutoff = now - dt.timedelta(seconds=xbee_tasks._IMAGE_RETRY_DELAY_SEC)
    sending_cutoff = now - dt.timedelta(seconds=stale_sending_sec)

    session = SessionLocal()
    try:
        failed_retryable = and_(
            models.ImageCapture.xbee_status == xbee_tasks._XBEESTATUS_FAILED,
            models.ImageCapture.xbee_last_error.is_not(None),
            or_(
                models.ImageCapture.xbee_last_error.ilike("%puerto serial%"),
                models.ImageCapture.xbee_last_error.ilike("%serial no está abierto%"),
                models.ImageCapture.xbee_last_error.ilike("%could not open port%"),
            ),
            or_(
                models.ImageCapture.xbee_last_attempt_at.is_(None),
                models.ImageCapture.xbee_last_attempt_at <= pending_cutoff,
            ),
        )
        pending_due = and_(
            models.ImageCapture.xbee_status == xbee_tasks._XBEESTATUS_PENDING,
            or_(
                models.ImageCapture.xbee_last_attempt_at.is_(None),
                models.ImageCapture.xbee_last_attempt_at <= pending_cutoff,
            ),
        )
        sending_stale = and_(
            models.ImageCapture.xbee_status == xbee_tasks._XBEESTATUS_SENDING,
            models.ImageCapture.xbee_last_attempt_at.is_not(None),
            models.ImageCapture.xbee_last_attempt_at <= sending_cutoff,
        )
        stmt = (
            select(models.ImageCapture.id)
            .where(models.ImageCapture.xbee_confirmed.is_(False))
            .where(models.ImageCapture.xbee_attempts < max_attempts)
            .where(or_(pending_due, sending_stale, failed_retryable))
            .order_by(models.ImageCapture.captured_at.asc())
            .limit(batch_size)
        )
        capture_id = session.execute(stmt).scalar_one_or_none()
        return str(capture_id) if capture_id else None
    except Exception:
        logger.exception("No se pudo buscar capturas pendientes para XBee")
        return None
    finally:
        session.close()


def _next_pending_alarm_id() -> str | None:
    ensure_db_initialized()
    if not xbee_alarm_enabled():
        return None
    batch_size = _parse_int(os.getenv("ARU_XBEE_RETRY_SWEEP_BATCH", "1"), 1)
    batch_size = max(1, min(50, batch_size))
    stale_sending_sec = _parse_int(os.getenv("ARU_XBEE_SENDING_STALE_SEC", "600"), 600)
    stale_sending_sec = max(xbee_tasks._ALARM_RETRY_DELAY_SEC, stale_sending_sec)

    now = xbee_tasks._utc_now()
    pending_cutoff = now - dt.timedelta(seconds=xbee_tasks._ALARM_RETRY_DELAY_SEC)
    sending_cutoff = now - dt.timedelta(seconds=stale_sending_sec)

    session = SessionLocal()
    try:
        failed_retryable = and_(
            models.Alarm.xbee_status == xbee_tasks._XBEESTATUS_FAILED,
            models.Alarm.xbee_last_error.is_not(None),
            or_(
                models.Alarm.xbee_last_error.ilike("%ack%"),
                models.Alarm.xbee_last_error.ilike("%timeout%"),
                models.Alarm.xbee_last_error.ilike("%puerto serial%"),
                models.Alarm.xbee_last_error.ilike("%serial no está abierto%"),
                models.Alarm.xbee_last_error.ilike("%could not open port%"),
            ),
            or_(
                models.Alarm.xbee_last_attempt_at.is_(None),
                models.Alarm.xbee_last_attempt_at <= pending_cutoff,
            ),
        )
        pending_due = and_(
            models.Alarm.xbee_status == xbee_tasks._XBEESTATUS_PENDING,
            or_(
                models.Alarm.xbee_last_attempt_at.is_(None),
                models.Alarm.xbee_last_attempt_at <= pending_cutoff,
            ),
        )
        sending_stale = and_(
            models.Alarm.xbee_status == xbee_tasks._XBEESTATUS_SENDING,
            models.Alarm.xbee_last_attempt_at.is_not(None),
            models.Alarm.xbee_last_attempt_at <= sending_cutoff,
        )
        stmt = (
            select(models.Alarm.id)
            .where(models.Alarm.xbee_confirmed.is_(False))
            .where(models.Alarm.xbee_attempts < xbee_tasks._ALARM_MAX_ATTEMPTS)
            .where(or_(pending_due, sending_stale, failed_retryable))
            .order_by(models.Alarm.alarm_at.asc())
            .limit(batch_size)
        )
        alarm_id = session.execute(stmt).scalar_one_or_none()
        return str(alarm_id) if alarm_id else None
    except Exception:
        logger.exception("No se pudo buscar alarmas pendientes para XBee")
        return None
    finally:
        session.close()


def _process_outbound(
    *,
    sender: XBeeSender,
    settings: XBeeSettings,
    device_mac: str,
    tzinfo,
) -> bool:
    alarm_id = _next_pending_alarm_id()
    if alarm_id:
        logger.info("XBee agent enviando alarma %s", alarm_id)
        xbee_tasks.send_alarm_with_sender(
            UUID(alarm_id),
            sender=sender,
            settings=settings,
            device_mac=device_mac,
            tzinfo=tzinfo,
        )
        return True

    capture_id = _next_pending_capture_id()
    if capture_id:
        xbee_snapshot = get_effective_xbee_config()
        logger.info(
            "XBee agent enviando captura %s (send_captures=%s image_mode=%s image_max_attempts=%s)",
            capture_id,
            xbee_snapshot.get("send_captures"),
            xbee_snapshot.get("image_mode"),
            xbee_snapshot.get("image_max_attempts"),
        )
        xbee_tasks.send_image_capture_with_sender(
            UUID(capture_id),
            sender=sender,
            settings=settings,
            device_mac=device_mac,
            tzinfo=tzinfo,
        )
        return True

    return False


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    _load_env_file()
    ensure_db_initialized()

    poll_sec = float(os.getenv("ARU_XBEE_AGENT_POLL_SEC", "0.2"))
    read_timeout = float(os.getenv("ARU_XBEE_AGENT_READ_TIMEOUT", "0.2"))

    while True:
        settings = XBeeSettings.from_env()
        if not settings.enabled:
            logger.info("XBee deshabilitado; esperando...")
            time.sleep(5)
            continue

        device_mac = settings.device_mac or detect_host_mac()
        if not device_mac:
            logger.error("No se pudo detectar MAC. Configura ARU_DEVICE_MAC/ARU_MAC.")
            time.sleep(5)
            continue

        device_mac = normalize_mac(device_mac) or device_mac
        tzinfo = xbee_tasks._resolve_capture_timezone()

        try:
            with XBeeSender(settings) as sender:
                xbee_snapshot = get_effective_xbee_config()
                logger.info(
                    "XBee agent iniciado. MAC=%s send_captures=%s send_alarms=%s image_mode=%s "
                    "image_max_attempts=%s chunk_size=%s wait_ack=%s ack_timeout=%.2f",
                    device_mac,
                    xbee_snapshot.get("send_captures"),
                    xbee_snapshot.get("send_alarms"),
                    xbee_snapshot.get("image_mode"),
                    xbee_snapshot.get("image_max_attempts"),
                    settings.chunk_size,
                    settings.wait_ack,
                    settings.ack_timeout,
                )
                while True:
                    settings = XBeeSettings.from_env()
                    if not settings.enabled:
                        logger.info("XBee deshabilitado en runtime; cerrando ciclo del agente.")
                        break
                    handled = _process_inbound(sender, device_mac, read_timeout)
                    sent = _process_outbound(
                        sender=sender,
                        settings=settings,
                        device_mac=device_mac,
                        tzinfo=tzinfo,
                    )
                    if not handled and not sent:
                        time.sleep(poll_sec)
        except Exception as exc:
            logger.exception("Error en XBee agent: %s", exc)
            time.sleep(2)


if __name__ == "__main__":
    main()
