from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import serial

from adam.tasks.xbee import _coerce_image_receipt
from adam.xbee.sender import ImageReceipt, XBeeSender, XBeeSettings, _parse_image_end_receipt


def _build_settings(*, chunk_size: int = 4) -> XBeeSettings:
    return XBeeSettings(
        enabled=True,
        port="loop://",
        baud=9600,
        parity_name="none",
        timeout=1.0,
        write_timeout=5.0,
        rtscts=False,
        ts_mode="boot",
        device_mac="AA:BB:CC:DD:EE:FF",
        project="adam",
        image_mode="full",
        image_format="jpeg",
        thumb_max_side=320,
        thumb_quality=60,
        full_quality=60,
        avif_speed=6,
        chunk_size=chunk_size,
        wait_ack=True,
        ack_timeout=1.0,
        require_ack=False,
        chunk_interval=0.0,
        header_bytes_delay=0.0,
        log_tx=False,
        log_image_chunks=False,
    )


class RecordingSender(XBeeSender):
    def __init__(self, settings: XBeeSettings, *, receipts: list[ImageReceipt | None] | None = None) -> None:
        super().__init__(settings)
        self.receipts = list(receipts or [])
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_chunks: list[bytes] = []
        self.ack_labels: list[str] = []
        self.wait_requests: list[tuple[str, str | None, int | None, float]] = []

    def send_message(
        self,
        *,
        device_mac: str,
        msg_type: str,
        data: dict[str, Any],
        ts_ms: int | None = None,
        msg_id: str | int | None = None,
    ) -> dict:
        payload = {
            "device_mac": device_mac,
            "msg_type": msg_type,
            "data": dict(data),
            "msg_id": msg_id,
            "ts_ms": ts_ms,
        }
        self.sent_messages.append(payload)
        return payload

    def send_bytes(self, payload: bytes) -> None:
        self.sent_chunks.append(bytes(payload))

    def _wait_ack_or_raise(self, *, timeout: float, label: str) -> None:
        self.ack_labels.append(label)

    def wait_for_image_end_receipt(
        self,
        *,
        capture_id: str,
        variant: str | None = None,
        attempt: int | None = None,
        timeout: float,
    ) -> ImageReceipt | None:
        self.wait_requests.append((capture_id, variant, attempt, timeout))
        if not self.receipts:
            return None
        return self.receipts.pop(0)


class _ScriptedReadSerial:
    def __init__(self, lines: list[str]) -> None:
        self.is_open = True
        self.timeout = 1.0
        self._lines = [line.encode("utf-8") for line in lines]
        self.readline_calls = 0

    def readline(self) -> bytes:
        self.readline_calls += 1
        if self._lines:
            return self._lines.pop(0)
        return b""


class XBeeSelectiveRetryTests(unittest.TestCase):
    def test_settings_from_env_reads_serial_write_timeout(self) -> None:
        env = {
            "ARU_XBEE_ENABLED": "1",
            "ARU_SERIAL_WRITE_TIMEOUT": "7.5",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            settings = XBeeSettings.from_env()

        self.assertEqual(settings.write_timeout, 7.5)

    def test_send_bytes_raises_runtime_error_on_serial_write_timeout(self) -> None:
        sender = XBeeSender(_build_settings())

        class _TimeoutSerial:
            is_open = True

            def write(self, payload: bytes) -> int:
                raise serial.SerialTimeoutException("write timeout")

            def flush(self) -> None:
                return None

        sender.serial = _TimeoutSerial()
        sender.serial_port = "/dev/serial0"

        with self.assertRaisesRegex(RuntimeError, "Timeout escribiendo al puerto serial /dev/serial0"):
            sender.send_bytes(b"payload")

    def test_wait_for_ack_ignores_late_image_end_receipt_until_plain_ack(self) -> None:
        sender = XBeeSender(_build_settings())
        sender.serial = _ScriptedReadSerial(
            [
                (
                    '{"ack":1,"kind":"image_end","capture_id":"cap-prev","variant":"full",'
                    '"image_ok":1,"attempt":4,"max_attempts":5}\n'
                ),
                "ACK\n",
            ]
        )

        sender.wait_for_ack(label="image_start", timeout=0.1)

        self.assertEqual(sender.serial.readline_calls, 2)

    def test_wait_for_image_end_receipt_ignores_receipt_from_previous_attempt(self) -> None:
        sender = XBeeSender(_build_settings())
        sender.serial = _ScriptedReadSerial(
            [
                (
                    '{"ack":1,"kind":"image_end","capture_id":"cap-ack","variant":"full",'
                    '"image_ok":0,"reason":"missing_chunks","attempt":4,"max_attempts":5}\n'
                ),
                (
                    '{"ack":1,"kind":"image_end","capture_id":"cap-ack","variant":"full",'
                    '"image_ok":1,"attempt":5,"max_attempts":5}\n'
                ),
            ]
        )

        receipt = sender.wait_for_image_end_receipt(
            capture_id="cap-ack",
            variant="full",
            attempt=5,
            timeout=0.1,
        )

        self.assertIsNotNone(receipt)
        self.assertEqual(receipt.attempt, 5)
        self.assertEqual(sender.serial.readline_calls, 2)

    def test_parse_image_end_receipt_keeps_retry_indices(self) -> None:
        receipt = _parse_image_end_receipt(
            (
                '{"ack":1,"kind":"image_end","capture_id":"cap-1","variant":"full",'
                '"image_ok":0,"reason":"missing_and_corrupt_chunks",'
                '"missing_chunks":[2,"4",-1,"bad",2],'
                '"corrupt_chunks":[1,"3",-1,"bad",1]}'
            ),
            capture_id="cap-1",
            variant="full",
        )

        self.assertIsNotNone(receipt)
        self.assertEqual(receipt.missing_chunks, (2, 4))
        self.assertEqual(receipt.corrupt_chunks, (1, 3))

    def test_coerce_image_receipt_keeps_retry_indices(self) -> None:
        receipt = _coerce_image_receipt(
            {
                "capture_id": "cap-1",
                "variant": "thumbnail",
                "image_ok": 0,
                "reason": "missing_and_corrupt_chunks",
                "missing_chunks": [1, "3", -1, "bad", 1],
                "corrupt_chunks": [0, "2", -1, "bad", 0],
            },
            capture_id="cap-1",
        )

        self.assertEqual(receipt.missing_chunks, (1, 3))
        self.assertEqual(receipt.corrupt_chunks, (0, 2))

    def test_send_image_bytes_resends_only_missing_chunks(self) -> None:
        sender = RecordingSender(
            _build_settings(chunk_size=4),
            receipts=[
                ImageReceipt(
                    capture_id="cap-1",
                    variant="thumbnail",
                    image_ok=False,
                    reason="missing_chunks",
                    received_bytes=8,
                    expected_bytes=12,
                    sha256=None,
                    expected_sha256=None,
                    attempt=1,
                    max_attempts=5,
                    missing_chunks=(1,),
                ),
                ImageReceipt(
                    capture_id="cap-1",
                    variant="thumbnail",
                    image_ok=True,
                    reason=None,
                    received_bytes=12,
                    expected_bytes=12,
                    sha256="ok",
                    expected_sha256="ok",
                    attempt=1,
                    max_attempts=5,
                    missing_chunks=(),
                ),
            ],
        )

        receipt = sender.send_image_bytes(
            device_mac="AA:BB:CC:DD:EE:FF",
            capture_id="cap-1",
            variant="thumbnail",
            payload_bytes=b"abcdefghijkl",
            start_data={"filename": "foto_20260319_150938.avif", "captured_at": "2026-03-19T15:09:38-05:00"},
            attempt=1,
            max_attempts=5,
        )

        self.assertIsNotNone(receipt)
        self.assertTrue(receipt.image_ok)
        self.assertEqual(sender.sent_messages[0]["data"]["chunk_checksum_alg"], "crc32")
        self.assertEqual(sender.sent_messages[0]["data"]["filename"], "foto_20260319_150938.avif")
        self.assertRegex(sender.sent_messages[1]["data"]["chunk_crc32"], r"^[0-9A-F]{8}$")
        self.assertEqual(
            [item["msg_type"] for item in sender.sent_messages],
            [
                "image_start",
                "image_chunk",
                "image_chunk",
                "image_chunk",
                "image_end",
                "image_chunk",
                "image_end",
            ],
        )
        self.assertEqual(
            sender.sent_chunks,
            [b"abcd", b"efgh", b"ijkl", b"efgh"],
        )

    def test_send_image_bytes_resends_missing_and_corrupt_chunks(self) -> None:
        sender = RecordingSender(
            _build_settings(chunk_size=4),
            receipts=[
                ImageReceipt(
                    capture_id="cap-1b",
                    variant="thumbnail",
                    image_ok=False,
                    reason="missing_and_corrupt_chunks",
                    received_bytes=8,
                    expected_bytes=12,
                    sha256=None,
                    expected_sha256=None,
                    attempt=1,
                    max_attempts=5,
                    missing_chunks=(1,),
                    corrupt_chunks=(2,),
                ),
                ImageReceipt(
                    capture_id="cap-1b",
                    variant="thumbnail",
                    image_ok=True,
                    reason=None,
                    received_bytes=12,
                    expected_bytes=12,
                    sha256="ok",
                    expected_sha256="ok",
                    attempt=1,
                    max_attempts=5,
                    missing_chunks=(),
                    corrupt_chunks=(),
                ),
            ],
        )

        receipt = sender.send_image_bytes(
            device_mac="AA:BB:CC:DD:EE:FF",
            capture_id="cap-1b",
            variant="thumbnail",
            payload_bytes=b"abcdefghijkl",
            attempt=1,
            max_attempts=5,
        )

        self.assertIsNotNone(receipt)
        self.assertTrue(receipt.image_ok)
        self.assertEqual(
            [item["msg_type"] for item in sender.sent_messages],
            [
                "image_start",
                "image_chunk",
                "image_chunk",
                "image_chunk",
                "image_end",
                "image_chunk",
                "image_chunk",
                "image_end",
            ],
        )
        self.assertEqual(
            sender.sent_chunks,
            [b"abcd", b"efgh", b"ijkl", b"efgh", b"ijkl"],
        )

    def test_send_image_file_can_retry_missing_chunks_from_receipt_lookup(self) -> None:
        sender = RecordingSender(
            _build_settings(chunk_size=4),
            receipts=[None, None],
        )
        lookup_receipts = iter(
            [
                ImageReceipt(
                    capture_id="cap-2",
                    variant="full",
                    image_ok=False,
                    reason="missing_chunks",
                    received_bytes=4,
                    expected_bytes=12,
                    sha256=None,
                    expected_sha256=None,
                    attempt=1,
                    max_attempts=5,
                    missing_chunks=(0, 2),
                ),
                ImageReceipt(
                    capture_id="cap-2",
                    variant="full",
                    image_ok=True,
                    reason=None,
                    received_bytes=12,
                    expected_bytes=12,
                    sha256="ok",
                    expected_sha256="ok",
                    attempt=1,
                    max_attempts=5,
                    missing_chunks=(),
                ),
            ]
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            image_path = Path(tmp_dir) / "image.jpg"
            image_path.write_bytes(b"abcdefghijkl")

            receipt = sender.send_image_file(
                device_mac="AA:BB:CC:DD:EE:FF",
                capture_id="cap-2",
                variant="full",
                file_path=image_path,
                payload_sha256="sha",
                attempt=1,
                max_attempts=5,
                receipt_lookup=lambda: next(lookup_receipts, None),
            )

        self.assertIsNotNone(receipt)
        self.assertTrue(receipt.image_ok)
        self.assertEqual(
            [item["msg_type"] for item in sender.sent_messages],
            [
                "image_start",
                "image_chunk",
                "image_chunk",
                "image_chunk",
                "image_end",
                "image_chunk",
                "image_chunk",
                "image_end",
            ],
        )
        self.assertEqual(
            sender.sent_chunks,
            [b"abcd", b"efgh", b"ijkl", b"abcd", b"ijkl"],
        )

    def test_send_image_bytes_restarts_full_stream_after_sha_mismatch_without_missing(self) -> None:
        sender = RecordingSender(
            _build_settings(chunk_size=4),
            receipts=[
                ImageReceipt(
                    capture_id="cap-3",
                    variant="full",
                    image_ok=False,
                    reason="missing_chunks",
                    received_bytes=8,
                    expected_bytes=12,
                    sha256=None,
                    expected_sha256=None,
                    attempt=1,
                    max_attempts=5,
                    missing_chunks=(1,),
                ),
                ImageReceipt(
                    capture_id="cap-3",
                    variant="full",
                    image_ok=False,
                    reason="sha256_mismatch",
                    received_bytes=12,
                    expected_bytes=12,
                    sha256="bad",
                    expected_sha256="ok",
                    attempt=1,
                    max_attempts=5,
                    missing_chunks=(),
                ),
                ImageReceipt(
                    capture_id="cap-3",
                    variant="full",
                    image_ok=True,
                    reason=None,
                    received_bytes=12,
                    expected_bytes=12,
                    sha256="ok",
                    expected_sha256="ok",
                    attempt=1,
                    max_attempts=5,
                    missing_chunks=(),
                ),
            ],
        )

        receipt = sender.send_image_bytes(
            device_mac="AA:BB:CC:DD:EE:FF",
            capture_id="cap-3",
            variant="full",
            payload_bytes=b"abcdefghijkl",
            attempt=1,
            max_attempts=5,
        )

        self.assertIsNotNone(receipt)
        self.assertTrue(receipt.image_ok)
        self.assertEqual(
            [item["msg_type"] for item in sender.sent_messages],
            [
                "image_start",
                "image_chunk",
                "image_chunk",
                "image_chunk",
                "image_end",
                "image_chunk",
                "image_end",
                "image_start",
                "image_chunk",
                "image_chunk",
                "image_chunk",
                "image_end",
            ],
        )
        self.assertEqual(
            sender.sent_chunks,
            [b"abcd", b"efgh", b"ijkl", b"efgh", b"abcd", b"efgh", b"ijkl"],
        )


if __name__ == "__main__":
    unittest.main()
