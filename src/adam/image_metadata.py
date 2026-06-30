"""Helpers for extracting metadata from image files."""
from __future__ import annotations

import hashlib
from pathlib import Path

HASH_CHUNK_SIZE = 1024 * 1024
JPEG_SOF_MARKERS = {
    0xC0,
    0xC1,
    0xC2,
    0xC3,
    0xC5,
    0xC6,
    0xC7,
    0xC9,
    0xCA,
    0xCB,
    0xCD,
    0xCE,
    0xCF,
}


def compute_sha256(file_path: Path) -> str:
    """Return the sha256 checksum of a file without loading it entirely into memory."""
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(HASH_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_jpeg_dimensions(file_path: Path) -> tuple[int, int] | None:
    """
    Return (width, height) by parsing JPEG SOF markers.

    This avoids decoding the full image, which is fast enough for per-capture metadata.
    """
    with file_path.open("rb") as handle:
        if handle.read(2) != b"\xFF\xD8":  # SOI
            return None

        while True:
            prefix = handle.read(1)
            if not prefix:
                return None
            if prefix != b"\xFF":
                continue

            marker_raw = handle.read(1)
            if not marker_raw:
                return None
            while marker_raw == b"\xFF":
                marker_raw = handle.read(1)
                if not marker_raw:
                    return None
            marker = marker_raw[0]

            # Standalone markers with no length.
            if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                continue

            # Start of Scan: metadata segments ended; dims should already be known.
            if marker == 0xDA:
                return None

            segment_length_raw = handle.read(2)
            if len(segment_length_raw) != 2:
                return None
            segment_length = int.from_bytes(segment_length_raw, "big")
            if segment_length < 2:
                return None

            if marker in JPEG_SOF_MARKERS:
                sof_header = handle.read(5)
                if len(sof_header) != 5:
                    return None
                height = int.from_bytes(sof_header[1:3], "big")
                width = int.from_bytes(sof_header[3:5], "big")
                if width <= 0 or height <= 0:
                    return None
                return width, height

            handle.seek(segment_length - 2, 1)

