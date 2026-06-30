"""Celery task that sends new image capture events over XBee."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import time
from pathlib import Path
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from celery import shared_task
from sqlalchemy import and_, or_, select, text

from adam.db import models
from adam.db.repositories import AlarmRepository, ImageCaptureRepository
from adam.db.session import SessionLocal, ensure_db_initialized
from adam.xbee.config import xbee_alarm_enabled, xbee_capture_enabled, xbee_image_max_attempts
from adam.xbee.sender import (
    ImageReceipt,
    XBeeSender,
    XBeeSettings,
    build_thumbnail,
    detect_host_mac,
    encode_image_to_avif_bytes,
)

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows or unsupported platforms.
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_XBEESTATUS_PENDING = "pending"
_XBEESTATUS_SENDING = "sending"
_XBEESTATUS_SENT = "sent"
_XBEESTATUS_CONFIRMED = "confirmed"
_XBEESTATUS_FAILED = "failed"
_XBEESTATUS_DISABLED = "disabled"
_IMAGE_RETRY_DELAY_SEC = 120
_ALARM_RETRY_DELAY_SEC = _IMAGE_RETRY_DELAY_SEC
_ALARM_MAX_ATTEMPTS = 5


def _image_max_attempts() -> int:
    return max(1, int(xbee_image_max_attempts()))


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class XBeeImageReceiptError(RuntimeError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class XBeeAlarmAckError(RuntimeError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _parse_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_bool(value: Any) -> bool | None:
    if value in (1, True, "1", "true", "True"):
        return True
    if value in (0, False, "0", "false", "False"):
        return False
    return None


def _parse_chunk_indices(value: Any) -> tuple[int, ...]:
    if value is None or isinstance(value, (str, bytes, bytearray)):
        return ()
    try:
        iterator = iter(value)
    except TypeError:
        return ()

    indices: list[int] = []
    seen: set[int] = set()
    for item in iterator:
        idx = _parse_int(item)
        if idx is None or idx < 0 or idx in seen:
            continue
        seen.add(idx)
        indices.append(idx)
    return tuple(indices)


def _xbee_agent_enabled() -> bool:
    return (os.getenv("ARU_XBEE_AGENT_ENABLED", "0") or "").strip().lower() in {"1", "true", "yes", "on"}


def _alarm_ack_matches(line: str) -> bool:
    cleaned = (line or "").strip()
    if not cleaned:
        return False
    if cleaned.upper() == "ACK":
        return True
    if not cleaned.startswith("{"):
        return False
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        return False
    if not isinstance(parsed, dict):
        return False
    ack_value = parsed.get("ack")
    return ack_value in (1, True, "1")


def _wait_for_alarm_ack(sender: XBeeSender, timeout: float) -> bool:
    deadline = time.monotonic() + float(timeout)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        line = sender.read_line(timeout=remaining)
        if not line:
            continue
        if _alarm_ack_matches(line):
            return True


def _coerce_image_receipt(payload: dict, *, capture_id: str) -> ImageReceipt:
    return ImageReceipt(
        capture_id=str(payload.get("capture_id") or capture_id),
        variant=str(payload.get("variant") or "").strip() or None,
        image_ok=_parse_bool(payload.get("image_ok")),
        reason=str(payload.get("reason") or "").strip() or None,
        received_bytes=_parse_int(payload.get("received_bytes")),
        expected_bytes=_parse_int(payload.get("expected_bytes")),
        sha256=str(payload.get("sha256") or "").strip() or None,
        expected_sha256=str(payload.get("expected_sha256") or "").strip() or None,
        attempt=_parse_int(payload.get("attempt")),
        max_attempts=_parse_int(payload.get("max_attempts")),
        missing_chunks=_parse_chunk_indices(payload.get("missing_chunks")),
        corrupt_chunks=_parse_chunk_indices(payload.get("corrupt_chunks")),
    )


def _lookup_image_receipt_from_db(
    session,
    *,
    capture_id: str,
    variant: str,
    attempt: int | None,
) -> ImageReceipt | None:
    """Fallback receipt check via Postgres when the serial receipt doesn't arrive.

    This relies on ARU inserting a row into `adam_messages` with `msg_type='image_receipt'` and `source='aru'`.
    """

    def _query(attempt_value: int | None) -> dict | None:
        attempt_text = str(attempt_value) if attempt_value is not None else None
        try:
            row = session.execute(
                text(
                    """
                    SELECT data
                    FROM adam_messages
                    WHERE msg_type = 'image_receipt'
                      AND source = 'aru'
                      AND data->>'capture_id' = :capture_id
                      AND data->>'variant' = :variant
                      AND (:attempt IS NULL OR data->>'attempt' = :attempt)
                    ORDER BY id DESC
                    LIMIT 1
                    """
                ),
                {"capture_id": str(capture_id), "variant": str(variant), "attempt": attempt_text},
            ).scalar_one_or_none()
        except Exception:
            try:
                session.rollback()
            except Exception:
                pass
            return None

        if row is None:
            return None
        if isinstance(row, dict):
            return row
        if isinstance(row, str):
            try:
                parsed = json.loads(row)
            except Exception:
                return None
            return parsed if isinstance(parsed, dict) else None
        return None

    payload = _query(attempt)
    if payload is None and attempt is not None:
        payload = _query(None)
    if payload is None:
        return None
    return _coerce_image_receipt(payload, capture_id=capture_id)


def _update_capture_state(
    capture_uuid: UUID,
    *,
    status: str,
    task_id: str | None = None,
    error: str | None = None,
) -> None:
    ensure_db_initialized()
    session = SessionLocal()
    repository = ImageCaptureRepository(session)
    try:
        capture = repository.get(capture_uuid)
        if capture is None:
            return
        capture.xbee_status = status
        capture.xbee_confirmed = status == _XBEESTATUS_CONFIRMED
        if task_id is not None:
            capture.xbee_last_task_id = task_id
        capture.xbee_last_error = error
        if status in {_XBEESTATUS_PENDING, _XBEESTATUS_DISABLED}:
            capture.xbee_sent_at = None
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("No se pudo actualizar estado XBee en DB (capture_id=%s)", capture_uuid)
    finally:
        session.close()


def _update_alarm_state(
    alarm_uuid: UUID,
    *,
    status: str,
    task_id: str | None = None,
    error: str | None = None,
) -> None:
    ensure_db_initialized()
    session = SessionLocal()
    try:
        alarm = session.get(models.Alarm, alarm_uuid)
        if alarm is None:
            return
        alarm.xbee_status = status
        alarm.xbee_confirmed = status == _XBEESTATUS_CONFIRMED
        if task_id is not None:
            alarm.xbee_last_task_id = task_id
        alarm.xbee_last_error = error
        if status in {_XBEESTATUS_PENDING, _XBEESTATUS_DISABLED}:
            alarm.xbee_sent_at = None
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("No se pudo actualizar estado XBee en DB (alarm_id=%s)", alarm_uuid)
    finally:
        session.close()


def _filename_for_payload(*, filename: str, image_format: str, image_mode: str) -> str:
    if not filename:
        return filename
    if image_mode == "none":
        return filename
    if (image_format or "").strip().lower() != "avif":
        return filename
    path = Path(filename)
    suffix = path.suffix.lower()
    if suffix in {".jpg", ".jpeg"}:
        return path.with_suffix(".avif").name
    if suffix == "":
        return f"{filename}.avif"
    return filename


def _relative_path_for_payload(*, relative_path: str, image_format: str, image_mode: str) -> str:
    if not relative_path:
        return relative_path
    if image_mode == "none":
        return relative_path
    if (image_format or "").strip().lower() != "avif":
        return relative_path
    path = Path(relative_path)
    suffix = path.suffix.lower()
    if suffix in {".jpg", ".jpeg"}:
        return str(path.with_suffix(".avif"))
    if suffix == "":
        return f"{relative_path}.avif"
    return relative_path


def _resolve_capture_timezone() -> dt.tzinfo:
    tz_name = (os.getenv("ARU_XBEE_CAPTURE_TZ") or os.getenv("TZ") or "UTC").strip() or "UTC"
    if tz_name.upper() in {"UTC", "Z"}:
        return dt.timezone.utc
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        logger.warning("Timezone %r no encontrada. Enviando captured_at en UTC.", tz_name)
        return dt.timezone.utc


def _format_iso8601_tz(value: dt.datetime, tzinfo: dt.tzinfo) -> str:
    aware = value
    if value.tzinfo is None:
        aware = value.replace(tzinfo=dt.timezone.utc)
    aware = aware.astimezone(tzinfo).replace(microsecond=0)
    return aware.isoformat()


def _epoch_ms(value: dt.datetime) -> int:
    aware = value
    if value.tzinfo is None:
        aware = value.replace(tzinfo=dt.timezone.utc)
    aware = aware.astimezone(dt.timezone.utc)
    return int(aware.timestamp() * 1000)


def _truthy(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _path_size_bytes(path: Path) -> int | None:
    try:
        return int(path.stat().st_size)
    except OSError:
        return None


def _is_serial_error(exc: BaseException) -> bool:
    try:
        import serial  # type: ignore[import-not-found]
    except Exception:
        serial = None  # type: ignore[assignment]

    if serial is not None and isinstance(exc, serial.SerialException):  # type: ignore[attr-defined]
        return True

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        cause = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
        if cause is None:
            break
        if serial is not None and isinstance(cause, serial.SerialException):  # type: ignore[attr-defined]
            return True
        current = cause

    message = str(exc).lower()
    return "puerto serial" in message or "serial no está abierto" in message


def _dump_avif_payload(*, image_path: Path, capture_id: str, variant: str, payload_bytes: bytes) -> None:
    if not payload_bytes:
        return
    dump_dir = image_path.parent / "avif"
    file_name = f"{image_path.stem}__{capture_id}__{variant}.avif"
    dump_path = dump_dir / file_name
    try:
        dump_dir.mkdir(parents=True, exist_ok=True)
        dump_path.write_bytes(payload_bytes)
        logger.info("Payload AVIF guardado antes de enviar por XBee: %s", dump_path)
    except OSError as exc:
        logger.warning("No se pudo guardar payload AVIF en %s: %s", dump_path, exc)


class _NoopLock:
    def close(self) -> None:
        return


def _acquire_xbee_lock():
    if not _truthy(os.getenv("ARU_XBEE_LOCK_ENABLED", "1")):
        return _NoopLock()
    if fcntl is None:
        return _NoopLock()
    lock_path = Path(os.getenv("ARU_XBEE_LOCK_PATH", "/tmp/aru_xbee_send.lock"))
    timeout_raw = os.getenv("ARU_XBEE_LOCK_TIMEOUT", "30")
    try:
        timeout = float(timeout_raw)
    except ValueError:
        timeout = 30.0
    timeout = max(0.0, timeout)

    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a+")
    except OSError as exc:
        logger.warning("No se pudo abrir lock XBee (%s): %s", lock_path, exc)
        return None

    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except BlockingIOError:
            if time.monotonic() >= deadline:
                handle.close()
                return None
            time.sleep(0.1)
        except OSError as exc:
            logger.warning("No se pudo adquirir lock XBee (%s): %s", lock_path, exc)
            handle.close()
            return None


def _release_xbee_lock(handle) -> None:
    if handle is None:
        return
    if fcntl is not None and hasattr(handle, "fileno"):
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
    try:
        handle.close()
    except Exception:
        pass


def send_image_capture_with_sender(
    capture_uuid: UUID,
    *,
    sender: XBeeSender,
    settings: XBeeSettings,
    device_mac: str,
    tzinfo: dt.tzinfo,
    task_id: str | None = None,
) -> None:
    """Send an image capture using an already-open XBeeSender."""
    session = SessionLocal()
    repository = ImageCaptureRepository(session)
    capture = None
    attempt: int | None = None
    max_attempts = _image_max_attempts()
    phase = "load_capture"
    send_started_monotonic = time.monotonic()
    try:
        capture = repository.get(capture_uuid)
        if capture is None:
            logger.warning("No existe image_captures.id=%s; omitiendo envío XBee.", capture_uuid)
            return

        started_at = _utc_now()
        capture.xbee_status = _XBEESTATUS_SENDING
        capture.xbee_confirmed = False
        if task_id is not None:
            capture.xbee_last_task_id = task_id
        capture.xbee_last_error = None
        capture.xbee_last_attempt_at = started_at
        capture.xbee_attempts = int(getattr(capture, "xbee_attempts", 0) or 0) + 1
        attempt = int(getattr(capture, "xbee_attempts", 0) or 0) or 1
        # Snapshot fields before commit so expire_on_commit can't reopen a transaction
        # while the sender waits on slow serial/XBee operations.
        capture_id_str = str(capture.id)
        captured_at = capture.captured_at
        capture_filename = capture.filename
        capture_hash_sha256 = capture.hash_sha256
        capture_media_attributes = capture.media_attributes
        capture_relative_path = str(getattr(capture, "relative_path", "") or "").strip()
        capture_absolute_path = str(capture.absolute_path)
        capture_path = Path(capture_absolute_path)
        capture_path_exists = capture_path.exists()
        capture_size_bytes = _path_size_bytes(capture_path) if capture_path_exists else None

        def make_receipt_lookup(variant: str):
            def _lookup() -> ImageReceipt | None:
                db_receipt = _lookup_image_receipt_from_db(
                    session,
                    capture_id=capture_id_str,
                    variant=variant,
                    attempt=attempt,
                )
                if db_receipt is not None:
                    logger.warning(
                        "Receipt no llegó por serial; usando DB (capture_id=%s variant=%s attempt=%s)",
                        capture_id_str,
                        variant,
                        attempt,
                    )
                return db_receipt

            return _lookup

        capture_metadata = capture.capture_metadata
        if isinstance(capture_metadata, dict):
            capture_metadata = dict(capture_metadata)
            for key in ("host", "device_id", "firmware_version"):
                capture_metadata.pop(key, None)
            if not capture_metadata:
                capture_metadata = None
        phase = "commit_sending_state"
        session.commit()

        data = {
            "capture_id": capture_id_str,
            "captured_at": _format_iso8601_tz(captured_at, tzinfo),
            "filename": _filename_for_payload(
                filename=capture_filename,
                image_format=settings.image_format,
                image_mode=settings.image_mode,
            ),
            "sha256": capture_hash_sha256,
            "media_attributes": capture_media_attributes,
            "capture_metadata": capture_metadata,
            "attempt": attempt,
            "max_attempts": max_attempts,
        }
        logger.info(
            "XBee capture send start: capture_id=%s attempt=%s/%s mode=%s target_format=%s path=%s exists=%s "
            "size_bytes=%s captured_at=%s chunk_size=%s wait_ack=%s ack_timeout=%.2f",
            capture_id_str,
            attempt,
            max_attempts,
            getattr(settings, "image_mode", None),
            getattr(settings, "image_format", None),
            capture_absolute_path,
            capture_path_exists,
            capture_size_bytes,
            _format_iso8601_tz(captured_at, tzinfo),
            getattr(settings, "chunk_size", None),
            getattr(settings, "wait_ack", None),
            float(getattr(settings, "ack_timeout", 0.0) or 0.0),
        )
        image_start_data = {
            "captured_at": data["captured_at"],
            "filename": data["filename"],
        }
        if capture_relative_path:
            image_start_data["relative_path"] = _relative_path_for_payload(
                relative_path=capture_relative_path,
                image_format=settings.image_format,
                image_mode=settings.image_mode,
            )

        phase = "send_image_capture_metadata"
        sender.send_message(device_mac=device_mac, msg_type="image_capture", data=data, msg_id=capture_id_str)
        phase = "wait_image_capture_ack"
        sender.wait_for_ack(label="image_capture")

        if settings.image_mode != "none":
            image_path = Path(capture_absolute_path)
            transfer_variant = "thumbnail" if settings.image_mode == "thumbnail" else "full"
            if settings.image_mode == "thumbnail":
                phase = "build_thumbnail"
                thumb_started_monotonic = time.monotonic()
                thumb_bytes = build_thumbnail(
                    image_path=image_path,
                    max_side=settings.thumb_max_side,
                    quality=settings.thumb_quality,
                    image_format=settings.image_format,
                    avif_speed=settings.avif_speed,
                )
                logger.info(
                    "XBee thumbnail preparado: capture_id=%s variant=thumbnail bytes=%s source_size_bytes=%s "
                    "target_format=%s quality=%s max_side=%s elapsed_ms=%s",
                    capture_id_str,
                    len(thumb_bytes),
                    _path_size_bytes(image_path),
                    settings.image_format,
                    settings.thumb_quality,
                    settings.thumb_max_side,
                    int((time.monotonic() - thumb_started_monotonic) * 1000),
                )
                if settings.image_format == "avif":
                    _dump_avif_payload(
                        image_path=image_path,
                        capture_id=capture_id_str,
                        variant="thumbnail",
                        payload_bytes=thumb_bytes,
                    )
                phase = "send_thumbnail_stream"
                receipt = sender.send_image_bytes(
                    device_mac=device_mac,
                    capture_id=capture_id_str,
                    variant="thumbnail",
                    payload_bytes=thumb_bytes,
                    image_format=settings.image_format,
                    start_data=image_start_data,
                    attempt=attempt,
                    max_attempts=max_attempts,
                    receipt_lookup=make_receipt_lookup("thumbnail"),
                )
                if receipt is None:
                    raise XBeeImageReceiptError("receipt_timeout")
                if receipt.image_ok is None:
                    raise XBeeImageReceiptError("receipt_invalid")
                if not receipt.image_ok:
                    raise XBeeImageReceiptError(receipt.reason or "receipt_nok")
            elif settings.image_mode == "full":
                image_format = settings.image_format
                suffix = image_path.suffix.lower()
                if suffix in {".jpg", ".jpeg"}:
                    source_format = "jpeg"
                else:
                    source_format = suffix.lstrip(".")

                if source_format and source_format == image_format and image_path.exists():
                    logger.info(
                        "XBee full image usa archivo fuente: capture_id=%s variant=full source_format=%s "
                        "target_format=%s size_bytes=%s",
                        capture_id_str,
                        source_format,
                        image_format,
                        _path_size_bytes(image_path),
                    )
                    phase = "send_full_file_stream"
                    receipt = sender.send_image_file(
                        device_mac=device_mac,
                        capture_id=capture_id_str,
                        variant="full",
                        file_path=image_path,
                        payload_sha256=capture_hash_sha256,
                        image_format=image_format,
                        start_data=image_start_data,
                        attempt=attempt,
                        max_attempts=max_attempts,
                        receipt_lookup=make_receipt_lookup("full"),
                    )
                else:
                    phase = "encode_full_avif"
                    encode_started_monotonic = time.monotonic()
                    payload_bytes = encode_image_to_avif_bytes(
                        image_path=image_path,
                        quality=settings.full_quality,
                        avif_speed=settings.avif_speed,
                    )
                    logger.info(
                        "XBee full transcode completado: capture_id=%s variant=full source_size_bytes=%s "
                        "avif_bytes=%s quality=%s speed=%s elapsed_ms=%s",
                        capture_id_str,
                        _path_size_bytes(image_path),
                        len(payload_bytes),
                        settings.full_quality,
                        settings.avif_speed,
                        int((time.monotonic() - encode_started_monotonic) * 1000),
                    )
                    _dump_avif_payload(
                        image_path=image_path,
                        capture_id=capture_id_str,
                        variant="full",
                        payload_bytes=payload_bytes,
                    )
                    phase = "send_full_avif_stream"
                    receipt = sender.send_image_bytes(
                        device_mac=device_mac,
                        capture_id=capture_id_str,
                        variant="full",
                        payload_bytes=payload_bytes,
                        image_format="avif",
                        start_data=image_start_data,
                        attempt=attempt,
                        max_attempts=max_attempts,
                        receipt_lookup=make_receipt_lookup("full"),
                    )
                if receipt is not None:
                    logger.info(
                        "XBee image receipt: capture_id=%s variant=%s attempt=%s/%s image_ok=%s reason=%s "
                        "received_bytes=%s expected_bytes=%s missing=%s corrupt=%s elapsed_ms=%s",
                        capture_id_str,
                        transfer_variant,
                        attempt,
                        max_attempts,
                        getattr(receipt, "image_ok", None),
                        getattr(receipt, "reason", None),
                        getattr(receipt, "received_bytes", None),
                        getattr(receipt, "expected_bytes", None),
                        list(getattr(receipt, "missing_chunks", ()) or ()),
                        list(getattr(receipt, "corrupt_chunks", ()) or ()),
                        int((time.monotonic() - send_started_monotonic) * 1000),
                    )
                phase = "validate_image_receipt"
                if receipt is None:
                    raise XBeeImageReceiptError("receipt_timeout")
                if receipt.image_ok is None:
                    raise XBeeImageReceiptError("receipt_invalid")
                if not receipt.image_ok:
                    raise XBeeImageReceiptError(receipt.reason or "receipt_nok")

        phase = "commit_success_state"
        if settings.image_mode == "none":
            capture.xbee_status = _XBEESTATUS_SENT
            capture.xbee_confirmed = bool(settings.wait_ack and settings.require_ack)
        else:
            capture.xbee_status = _XBEESTATUS_CONFIRMED
            capture.xbee_confirmed = True
        capture.xbee_sent_at = _utc_now()
        capture.xbee_last_error = None
        session.commit()
        logger.info(
            "XBee capture send success: capture_id=%s attempt=%s/%s mode=%s elapsed_ms=%s",
            capture_id_str,
            attempt,
            max_attempts,
            settings.image_mode,
            int((time.monotonic() - send_started_monotonic) * 1000),
        )
    except XBeeImageReceiptError as exc:
        current_attempt = attempt or int(getattr(capture, "xbee_attempts", 0) or 0) or 1
        will_retry = current_attempt < max_attempts
        if capture is not None:
            try:
                capture.xbee_confirmed = False
                if task_id is not None:
                    capture.xbee_last_task_id = task_id
                capture.xbee_last_error = exc.reason
                capture.xbee_last_attempt_at = _utc_now()
                if will_retry:
                    capture.xbee_status = _XBEESTATUS_PENDING
                    capture.xbee_sent_at = None
                else:
                    capture.xbee_status = _XBEESTATUS_FAILED
                session.commit()
            except Exception:  # pragma: no cover - defensive
                session.rollback()
                logger.exception(
                    "No se pudo actualizar estado XBee en DB tras receipt error (capture_id=%s)", capture_uuid
                )
        if will_retry:
            logger.warning(
                "Receipt XBee no llegó (%s); quedará en pending para reintento "
                "(capture_id=%s attempt=%s/%s phase=%s elapsed_ms=%s)",
                exc.reason,
                capture_uuid,
                current_attempt,
                max_attempts,
                phase,
                int((time.monotonic() - send_started_monotonic) * 1000),
            )
            return
        logger.error(
            "Receipt XBee falló (%s); agotados reintentos "
            "(capture_id=%s attempt=%s/%s phase=%s elapsed_ms=%s)",
            exc.reason,
            capture_uuid,
            current_attempt,
            max_attempts,
            phase,
            int((time.monotonic() - send_started_monotonic) * 1000),
        )
        return
    except Exception as exc:
        should_retry = _is_serial_error(exc)
        current_attempt = attempt or int(getattr(capture, "xbee_attempts", 0) or 0) or 1
        will_retry = should_retry and current_attempt < max_attempts
        if capture is not None:
            try:
                capture.xbee_confirmed = False
                if task_id is not None:
                    capture.xbee_last_task_id = task_id
                capture.xbee_last_error = str(exc)
                capture.xbee_last_attempt_at = _utc_now()
                if will_retry:
                    capture.xbee_status = _XBEESTATUS_PENDING
                    capture.xbee_sent_at = None
                else:
                    capture.xbee_status = _XBEESTATUS_FAILED
                session.commit()
            except Exception:  # pragma: no cover - defensive
                session.rollback()
                logger.exception("No se pudo actualizar estado XBee en DB tras fallo (capture_id=%s)", capture_uuid)
        if will_retry:
            logger.warning(
                "Fallo serial XBee; quedará en pending para reintento "
                "(capture_id=%s attempt=%s/%s phase=%s elapsed_ms=%s): %s",
                capture_uuid,
                current_attempt,
                max_attempts,
                phase,
                int((time.monotonic() - send_started_monotonic) * 1000),
                exc,
            )
            return
        logger.exception(
            "Fallo envío XBee (capture_id=%s phase=%s elapsed_ms=%s)",
            capture_uuid,
            phase,
            int((time.monotonic() - send_started_monotonic) * 1000),
        )
        raise
    finally:
        session.close()


@shared_task(name="adam.tasks.xbee.send_image_capture", bind=True)
def send_image_capture(self, capture_id: str) -> None:
    ensure_db_initialized()
    if _xbee_agent_enabled():
        logger.info("XBee agent habilitado; omitiendo envío directo capture_id=%s", capture_id)
        return
    task_id = getattr(self.request, "id", None)
    try:
        capture_uuid = UUID(str(capture_id))
    except ValueError:
        logger.warning("capture_id inválido; omitiendo envío XBee: %r", capture_id)
        return

    if not xbee_capture_enabled():
        _update_capture_state(capture_uuid, status=_XBEESTATUS_DISABLED, task_id=task_id, error=None)
        return
    settings = XBeeSettings.from_env()

    tzinfo = _resolve_capture_timezone()

    device_mac = settings.device_mac or detect_host_mac()
    if not device_mac:
        logger.warning(
            "ARU_XBEE_ENABLED=1 pero no se pudo detectar MAC. Configura ARU_DEVICE_MAC/ARU_MAC (o ARU_MAC_IFACE)."
        )
        _update_capture_state(capture_uuid, status=_XBEESTATUS_FAILED, task_id=task_id, error="missing_device_mac")
        return

    lock_handle = _acquire_xbee_lock()
    if lock_handle is None:
        logger.warning("XBee ocupado; omitiendo envío capture_id=%s", capture_id)
        _update_capture_state(capture_uuid, status=_XBEESTATUS_PENDING, task_id=task_id, error="xbee_lock_busy")
        return

    try:
        with XBeeSender(settings) as sender:
            send_image_capture_with_sender(
                capture_uuid,
                sender=sender,
                settings=settings,
                device_mac=device_mac,
                tzinfo=tzinfo,
                task_id=task_id,
            )
    finally:
        _release_xbee_lock(lock_handle)


def send_alarm_with_sender(
    alarm_uuid: UUID,
    *,
    sender: XBeeSender,
    settings: XBeeSettings,
    device_mac: str,
    tzinfo: dt.tzinfo,
    task_id: str | None = None,
) -> None:
    """Send an alarm using an already-open XBeeSender."""
    session = SessionLocal()
    repository = AlarmRepository(session)
    alarm = None
    attempt: int | None = None
    try:
        alarm = repository.get(alarm_uuid)
        if alarm is None:
            logger.warning("No existe alarms.id=%s; omitiendo envío XBee.", alarm_uuid)
            return

        started_at = _utc_now()
        alarm.xbee_status = _XBEESTATUS_SENDING
        alarm.xbee_confirmed = False
        if task_id is not None:
            alarm.xbee_last_task_id = task_id
        alarm.xbee_last_error = None
        alarm.xbee_last_attempt_at = started_at
        alarm.xbee_attempts = int(getattr(alarm, "xbee_attempts", 0) or 0) + 1
        alarm_id_str = str(alarm.id)
        attempt = int(getattr(alarm, "xbee_attempts", 0) or 0) or 1
        max_attempts = _ALARM_MAX_ATTEMPTS
        alarm_at = alarm.alarm_at
        alarm_description = alarm.description
        alarm_project = alarm.project or "adam"
        alarm_metadata = alarm.alarm_metadata
        alarm_device_id = alarm.device_id
        alarm_firmware_version = alarm.firmware_version
        session.commit()
        data = {
            "alarm_id": alarm_id_str,
            "description": alarm_description,
            "alarm_at": _format_iso8601_tz(alarm_at, tzinfo),
            "project": alarm_project,
            "attempt": attempt,
            "max_attempts": max_attempts,
        }
        if alarm_metadata:
            data["alarm_metadata"] = alarm_metadata
        if alarm_device_id:
            data["device_id"] = alarm_device_id
        if alarm_firmware_version:
            data["firmware_version"] = alarm_firmware_version

        sender.send_message(device_mac=device_mac, msg_type="alarma", data=data, msg_id=alarm_id_str)
        if not _wait_for_alarm_ack(sender, timeout=settings.ack_timeout):
            raise XBeeAlarmAckError("ack_timeout")

        alarm.xbee_status = _XBEESTATUS_SENT
        alarm.xbee_confirmed = True
        alarm.xbee_sent_at = _utc_now()
        alarm.xbee_last_error = None
        session.commit()
    except XBeeAlarmAckError as exc:
        current_attempt = attempt or int(getattr(alarm, "xbee_attempts", 0) or 0) or 1
        will_retry = current_attempt < _ALARM_MAX_ATTEMPTS
        if alarm is not None:
            try:
                alarm.xbee_confirmed = False
                if task_id is not None:
                    alarm.xbee_last_task_id = task_id
                alarm.xbee_last_error = exc.reason
                alarm.xbee_last_attempt_at = _utc_now()
                if will_retry:
                    alarm.xbee_status = _XBEESTATUS_PENDING
                    alarm.xbee_sent_at = None
                else:
                    alarm.xbee_status = _XBEESTATUS_FAILED
                session.commit()
            except Exception:  # pragma: no cover - defensive
                session.rollback()
                logger.exception("No se pudo actualizar estado XBee en DB tras ack timeout (alarm_id=%s)", alarm_uuid)
        if will_retry:
            logger.warning(
                "ACK XBee no llegó; quedará en pending para reintento (alarm_id=%s attempt=%s/%s)",
                alarm_uuid,
                current_attempt,
                _ALARM_MAX_ATTEMPTS,
            )
            return
        logger.error(
            "ACK XBee falló; agotados reintentos (alarm_id=%s attempt=%s/%s)",
            alarm_uuid,
            current_attempt,
            _ALARM_MAX_ATTEMPTS,
        )
        return
    except Exception as exc:
        current_attempt = attempt or int(getattr(alarm, "xbee_attempts", 0) or 0) or 1
        should_retry = _is_serial_error(exc)
        will_retry = should_retry and current_attempt < _ALARM_MAX_ATTEMPTS
        if alarm is not None:
            try:
                alarm.xbee_confirmed = False
                if task_id is not None:
                    alarm.xbee_last_task_id = task_id
                alarm.xbee_last_error = str(exc)
                alarm.xbee_last_attempt_at = _utc_now()
                if will_retry:
                    alarm.xbee_status = _XBEESTATUS_PENDING
                    alarm.xbee_sent_at = None
                else:
                    alarm.xbee_status = _XBEESTATUS_FAILED
                session.commit()
            except Exception:  # pragma: no cover - defensive
                session.rollback()
                logger.exception("No se pudo actualizar estado XBee en DB tras fallo (alarm_id=%s)", alarm_uuid)
        if will_retry:
            logger.warning(
                "Fallo XBee alarma; quedará en pending para reintento (alarm_id=%s attempt=%s/%s): %s",
                alarm_uuid,
                current_attempt,
                _ALARM_MAX_ATTEMPTS,
                exc,
            )
            return
        logger.exception("Fallo envío XBee alarma (alarm_id=%s)", alarm_uuid)
        raise
    finally:
        session.close()


@shared_task(name="adam.tasks.xbee.send_alarm", bind=True)
def send_alarm(self, alarm_id: str) -> None:
    ensure_db_initialized()
    if _xbee_agent_enabled():
        logger.info("XBee agent habilitado; omitiendo envío directo alarm_id=%s", alarm_id)
        return
    task_id = getattr(self.request, "id", None)
    try:
        alarm_uuid = UUID(str(alarm_id))
    except ValueError:
        logger.warning("alarm_id inválido; omitiendo envío XBee: %r", alarm_id)
        return

    if not xbee_alarm_enabled():
        _update_alarm_state(alarm_uuid, status=_XBEESTATUS_DISABLED, task_id=task_id, error=None)
        return
    settings = XBeeSettings.from_env()

    tzinfo = _resolve_capture_timezone()

    device_mac = settings.device_mac or detect_host_mac()
    if not device_mac:
        logger.warning(
            "ARU_XBEE_ENABLED=1 pero no se pudo detectar MAC. Configura ARU_DEVICE_MAC/ARU_MAC (o ARU_MAC_IFACE)."
        )
        _update_alarm_state(alarm_uuid, status=_XBEESTATUS_FAILED, task_id=task_id, error="missing_device_mac")
        return

    lock_handle = _acquire_xbee_lock()
    if lock_handle is None:
        logger.warning("XBee ocupado; omitiendo envío alarm_id=%s", alarm_id)
        _update_alarm_state(alarm_uuid, status=_XBEESTATUS_PENDING, task_id=task_id, error="xbee_lock_busy")
        return
    try:
        with XBeeSender(settings) as sender:
            send_alarm_with_sender(
                alarm_uuid,
                sender=sender,
                settings=settings,
                device_mac=device_mac,
                tzinfo=tzinfo,
                task_id=task_id,
            )
    finally:
        _release_xbee_lock(lock_handle)


@shared_task(name="adam.tasks.xbee.enqueue_pending_image_captures")
def enqueue_pending_image_captures() -> int:
    """Re-encola envíos XBee pendientes para tolerar reinicios del worker (ETA retries no son persistentes)."""
    ensure_db_initialized()
    if _xbee_agent_enabled():
        return 0
    if not xbee_capture_enabled():
        return 0
    max_attempts = _image_max_attempts()

    sweep_sec = _parse_int(os.getenv("ARU_XBEE_RETRY_SWEEP_SEC", "180")) or 180
    if sweep_sec <= 0:
        return 0

    batch_size = _parse_int(os.getenv("ARU_XBEE_RETRY_SWEEP_BATCH", "1")) or 1
    batch_size = max(1, min(50, batch_size))

    stale_sending_sec = _parse_int(os.getenv("ARU_XBEE_SENDING_STALE_SEC", "600")) or 600
    stale_sending_sec = max(_IMAGE_RETRY_DELAY_SEC, stale_sending_sec)

    now = _utc_now()
    pending_cutoff = now - dt.timedelta(seconds=_IMAGE_RETRY_DELAY_SEC)
    sending_cutoff = now - dt.timedelta(seconds=stale_sending_sec)

    session = SessionLocal()
    try:
        failed_retryable = and_(
            models.ImageCapture.xbee_status == _XBEESTATUS_FAILED,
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
            models.ImageCapture.xbee_status == _XBEESTATUS_PENDING,
            or_(
                models.ImageCapture.xbee_last_attempt_at.is_(None),
                models.ImageCapture.xbee_last_attempt_at <= pending_cutoff,
            ),
        )
        sending_stale = and_(
            models.ImageCapture.xbee_status == _XBEESTATUS_SENDING,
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
        capture_ids = [str(row[0]) for row in session.execute(stmt).all()]
    except Exception:
        logger.exception("No se pudo buscar capturas pendientes para retry XBee")
        return 0
    finally:
        session.close()

    scheduled = 0
    for pending_id in capture_ids:
        try:
            send_image_capture.delay(pending_id)
            scheduled += 1
        except Exception:
            logger.exception("No se pudo encolar envío XBee (capture_id=%s)", pending_id)

    if scheduled:
        logger.info("Encolados %s reintentos XBee", scheduled)
    return scheduled


@shared_task(name="adam.tasks.xbee.enqueue_pending_alarms")
def enqueue_pending_alarms() -> int:
    """Re-encola alarmas pendientes para tolerar reinicios del worker."""
    ensure_db_initialized()
    if _xbee_agent_enabled():
        return 0
    if not xbee_alarm_enabled():
        return 0

    sweep_sec = _parse_int(os.getenv("ARU_XBEE_ALARM_RETRY_SWEEP_SEC")) or _parse_int(
        os.getenv("ARU_XBEE_RETRY_SWEEP_SEC", "180")
    )
    if not sweep_sec or sweep_sec <= 0:
        return 0

    batch_size = _parse_int(os.getenv("ARU_XBEE_RETRY_SWEEP_BATCH", "1")) or 1
    batch_size = max(1, min(50, batch_size))

    stale_sending_sec = _parse_int(os.getenv("ARU_XBEE_SENDING_STALE_SEC", "600")) or 600
    stale_sending_sec = max(_ALARM_RETRY_DELAY_SEC, stale_sending_sec)

    now = _utc_now()
    pending_cutoff = now - dt.timedelta(seconds=_ALARM_RETRY_DELAY_SEC)
    sending_cutoff = now - dt.timedelta(seconds=stale_sending_sec)

    session = SessionLocal()
    try:
        failed_retryable = and_(
            models.Alarm.xbee_status == _XBEESTATUS_FAILED,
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
            models.Alarm.xbee_status == _XBEESTATUS_PENDING,
            or_(
                models.Alarm.xbee_last_attempt_at.is_(None),
                models.Alarm.xbee_last_attempt_at <= pending_cutoff,
            ),
        )
        sending_stale = and_(
            models.Alarm.xbee_status == _XBEESTATUS_SENDING,
            models.Alarm.xbee_last_attempt_at.is_not(None),
            models.Alarm.xbee_last_attempt_at <= sending_cutoff,
        )
        stmt = (
            select(models.Alarm.id)
            .where(models.Alarm.xbee_confirmed.is_(False))
            .where(models.Alarm.xbee_attempts < _ALARM_MAX_ATTEMPTS)
            .where(or_(pending_due, sending_stale, failed_retryable))
            .order_by(models.Alarm.alarm_at.asc())
            .limit(batch_size)
        )
        alarm_ids = [str(row[0]) for row in session.execute(stmt).all()]
    except Exception:
        logger.exception("No se pudo buscar alarmas pendientes para retry XBee")
        return 0
    finally:
        session.close()

    scheduled = 0
    for pending_id in alarm_ids:
        try:
            send_alarm.delay(pending_id)
            scheduled += 1
        except Exception:
            logger.exception("No se pudo encolar envío XBee (alarm_id=%s)", pending_id)

    if scheduled:
        logger.info("Encolados %s reintentos XBee (alarmas)", scheduled)
    return scheduled
