from __future__ import annotations

import datetime as dt
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from adam.tasks import xbee as xbee_tasks


class _ExpiringRecord:
    def __init__(self, **values) -> None:
        object.__setattr__(self, "_expired", False)
        for key, value in values.items():
            object.__setattr__(self, key, value)

    def mark_expired(self) -> None:
        object.__setattr__(self, "_expired", True)

    def __getattribute__(self, name: str):
        if name.startswith("_") or name in {"mark_expired"}:
            return object.__getattribute__(self, name)
        if object.__getattribute__(self, "_expired"):
            raise RuntimeError(f"unexpected ORM refresh for {name}")
        return object.__getattribute__(self, name)


class _FakeSession:
    def __init__(self, record) -> None:
        self.record = record
        self.commit_calls = 0
        self.rollback_calls = 0
        self.closed = False

    def commit(self) -> None:
        self.commit_calls += 1
        if self.commit_calls == 1:
            self.record.mark_expired()

    def rollback(self) -> None:
        self.rollback_calls += 1

    def close(self) -> None:
        self.closed = True


class _FakeImageCaptureRepository:
    def __init__(self, session: _FakeSession) -> None:
        self.session = session

    def get(self, capture_uuid: uuid.UUID):
        return self.session.record


class _FakeAlarmRepository:
    def __init__(self, session: _FakeSession) -> None:
        self.session = session

    def get(self, alarm_uuid: uuid.UUID):
        return self.session.record


class _RecordingSender:
    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []
        self.ack_labels: list[str] = []
        self.image_file_calls: list[dict[str, object]] = []

    def send_message(
        self,
        *,
        device_mac: str,
        msg_type: str,
        data: dict[str, object],
        ts_ms: int | None = None,
        msg_id: str | int | None = None,
    ) -> dict[str, object]:
        payload = {
            "device_mac": device_mac,
            "msg_type": msg_type,
            "data": dict(data),
            "ts_ms": ts_ms,
            "msg_id": msg_id,
        }
        self.messages.append(payload)
        return payload

    def wait_for_ack(self, *, label: str) -> None:
        self.ack_labels.append(label)

    def send_image_file(
        self,
        *,
        device_mac: str,
        capture_id: str,
        variant: str,
        file_path: Path,
        payload_sha256: str,
        image_format: str,
        start_data: dict[str, object],
        attempt: int,
        max_attempts: int,
        receipt_lookup,
    ):
        self.image_file_calls.append(
            {
                "device_mac": device_mac,
                "capture_id": capture_id,
                "variant": variant,
                "file_path": str(file_path),
                "payload_sha256": payload_sha256,
                "image_format": image_format,
                "start_data": dict(start_data),
                "attempt": attempt,
                "max_attempts": max_attempts,
            }
        )
        return SimpleNamespace(image_ok=True, reason=None)


class XBeeSessionExpiryTests(unittest.TestCase):
    def test_send_image_capture_with_sender_does_not_read_expired_capture(self) -> None:
        capture = _ExpiringRecord(
            id=uuid.uuid4(),
            captured_at=dt.datetime(2026, 3, 27, 18, 46, 41, tzinfo=dt.timezone.utc),
            filename="foto.avif",
            hash_sha256="abc123",
            media_attributes={"width": 10, "height": 20},
            capture_metadata={"host": "http://localhost:8076", "stage": "test"},
            relative_path="foto.avif",
            absolute_path="/tmp/foto.avif",
            xbee_attempts=0,
            xbee_status=None,
            xbee_confirmed=False,
            xbee_last_task_id=None,
            xbee_last_error=None,
            xbee_last_attempt_at=None,
            xbee_sent_at=None,
        )
        session = _FakeSession(capture)
        sender = _RecordingSender()
        settings = SimpleNamespace(
            image_mode="none",
            image_format="avif",
            thumb_max_side=320,
            thumb_quality=60,
            full_quality=60,
            avif_speed=6,
            wait_ack=True,
            require_ack=False,
            ack_timeout=1.0,
        )

        with mock.patch.object(xbee_tasks, "SessionLocal", return_value=session):
            with mock.patch.object(xbee_tasks, "ImageCaptureRepository", _FakeImageCaptureRepository):
                xbee_tasks.send_image_capture_with_sender(
                    uuid.uuid4(),
                    sender=sender,
                    settings=settings,
                    device_mac="AA:BB:CC:DD:EE:FF",
                    tzinfo=dt.timezone.utc,
                    task_id="task-1",
                )

        self.assertEqual(session.commit_calls, 2)
        self.assertTrue(session.closed)
        self.assertEqual(sender.ack_labels, ["image_capture"])
        self.assertEqual(sender.messages[0]["msg_type"], "image_capture")
        self.assertEqual(sender.messages[0]["data"]["attempt"], 1)

    def test_send_alarm_with_sender_does_not_read_expired_alarm(self) -> None:
        alarm = _ExpiringRecord(
            id=uuid.uuid4(),
            description="Camera unavailable",
            alarm_at=dt.datetime(2026, 3, 27, 18, 46, 41, tzinfo=dt.timezone.utc),
            project="adam",
            alarm_metadata={"reason": "camera_unavailable"},
            device_id="2C:CF:67:57:E3:50",
            firmware_version="0.1.0",
            xbee_attempts=0,
            xbee_status=None,
            xbee_confirmed=False,
            xbee_last_task_id=None,
            xbee_last_error=None,
            xbee_last_attempt_at=None,
            xbee_sent_at=None,
        )
        session = _FakeSession(alarm)
        sender = _RecordingSender()
        settings = SimpleNamespace(ack_timeout=1.0)

        with mock.patch.object(xbee_tasks, "SessionLocal", return_value=session):
            with mock.patch.object(xbee_tasks, "AlarmRepository", _FakeAlarmRepository):
                with mock.patch.object(xbee_tasks, "_wait_for_alarm_ack", return_value=True):
                    xbee_tasks.send_alarm_with_sender(
                        uuid.uuid4(),
                        sender=sender,
                        settings=settings,
                        device_mac="AA:BB:CC:DD:EE:FF",
                        tzinfo=dt.timezone.utc,
                        task_id="task-2",
                    )

        self.assertEqual(session.commit_calls, 2)
        self.assertTrue(session.closed)
        self.assertEqual(sender.messages[0]["msg_type"], "alarma")
        self.assertEqual(sender.messages[0]["data"]["attempt"], 1)

    def test_send_image_capture_with_sender_full_mode_does_not_read_expired_capture(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            image_path = Path(tmpdir) / "foto.avif"
            image_path.write_bytes(b"fake-avif")

            capture = _ExpiringRecord(
                id=uuid.uuid4(),
                captured_at=dt.datetime(2026, 3, 27, 18, 46, 41, tzinfo=dt.timezone.utc),
                filename=image_path.name,
                hash_sha256="abc123",
                media_attributes={"width": 10, "height": 20},
                capture_metadata={"host": "http://localhost:8076", "stage": "test"},
                relative_path=image_path.name,
                absolute_path=str(image_path),
                xbee_attempts=0,
                xbee_status=None,
                xbee_confirmed=False,
                xbee_last_task_id=None,
                xbee_last_error=None,
                xbee_last_attempt_at=None,
                xbee_sent_at=None,
            )
            session = _FakeSession(capture)
            sender = _RecordingSender()
            settings = SimpleNamespace(
                image_mode="full",
                image_format="avif",
                thumb_max_side=320,
                thumb_quality=60,
                full_quality=60,
                avif_speed=6,
                wait_ack=True,
                require_ack=False,
                ack_timeout=1.0,
            )

            with mock.patch.object(xbee_tasks, "SessionLocal", return_value=session):
                with mock.patch.object(xbee_tasks, "ImageCaptureRepository", _FakeImageCaptureRepository):
                    xbee_tasks.send_image_capture_with_sender(
                        uuid.uuid4(),
                        sender=sender,
                        settings=settings,
                        device_mac="AA:BB:CC:DD:EE:FF",
                        tzinfo=dt.timezone.utc,
                        task_id="task-3",
                    )

        self.assertEqual(session.commit_calls, 2)
        self.assertTrue(session.closed)
        self.assertEqual(sender.ack_labels, ["image_capture"])
        self.assertEqual(sender.image_file_calls[0]["payload_sha256"], "abc123")
        self.assertEqual(sender.image_file_calls[0]["attempt"], 1)


if __name__ == "__main__":
    unittest.main()
