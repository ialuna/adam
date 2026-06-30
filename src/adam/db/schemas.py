"""Data schemas for image capture metadata."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict


@dataclass(slots=True)
class ImageCaptureCreate:
    filename: str
    relative_path: str
    absolute_path: str
    captured_at: dt.datetime
    capture_task_id: str
    quality: int
    file_format: str = "jpeg"
    file_source: str = "local_camera"
    hash_sha256: Optional[str] = None
    media_attributes: Optional[dict[str, Any]] = None
    camera_id: Optional[str] = None
    device_id: Optional[str] = None
    firmware_version: Optional[str] = None
    capture_metadata: Optional[dict[str, Any]] = None


class ImageCaptureRead(BaseModel):
    id: UUID
    filename: str
    relative_path: str
    absolute_path: str
    captured_at: dt.datetime
    capture_task_id: str
    camera_id: Optional[str] = None
    device_id: Optional[str] = None
    firmware_version: Optional[str] = None
    quality: int
    file_format: Optional[str] = None
    file_source: Optional[str] = None
    hash_sha256: Optional[str] = None
    media_attributes: Optional[dict[str, Any]] = None
    capture_metadata: Optional[dict[str, Any]] = None
    xbee_status: Optional[str] = None
    xbee_confirmed: bool = False
    xbee_attempts: int = 0
    xbee_last_attempt_at: Optional[dt.datetime] = None
    xbee_sent_at: Optional[dt.datetime] = None
    xbee_last_error: Optional[str] = None
    xbee_last_task_id: Optional[str] = None
    created_at: dt.datetime

    model_config = ConfigDict(from_attributes=True)


class ImageCaptureListResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[ImageCaptureRead]


@dataclass(slots=True)
class AlarmCreate:
    description: str
    alarm_at: dt.datetime
    project: str = "adam"
    alarm_metadata: Optional[dict[str, Any]] = None
    device_id: Optional[str] = None
    firmware_version: Optional[str] = None


class AlarmRead(BaseModel):
    id: UUID
    description: str
    alarm_at: dt.datetime
    project: str
    alarm_metadata: Optional[dict[str, Any]] = None
    device_id: Optional[str] = None
    firmware_version: Optional[str] = None
    xbee_status: Optional[str] = None
    xbee_confirmed: bool = False
    xbee_attempts: int = 0
    xbee_last_attempt_at: Optional[dt.datetime] = None
    xbee_sent_at: Optional[dt.datetime] = None
    xbee_last_error: Optional[str] = None
    xbee_last_task_id: Optional[str] = None
    created_at: dt.datetime

    model_config = ConfigDict(from_attributes=True)


class AlarmListResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[AlarmRead]
