"""SQLAlchemy models used by Adam."""
from __future__ import annotations

import datetime as dt
import uuid
from typing import Optional

from sqlalchemy import Boolean, DateTime, Index, Integer, JSON, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Base class for all ORM models."""


class ImageCapture(Base):
    """Metadata stored for each still image produced by Celery."""

    __tablename__ = "image_captures"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    relative_path: Mapped[str] = mapped_column(String(512), nullable=False)
    absolute_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    captured_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    capture_task_id: Mapped[str] = mapped_column(String(128), nullable=False)
    camera_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    device_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    firmware_version: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    quality: Mapped[int] = mapped_column(Integer, nullable=False, default=90)
    file_format: Mapped[Optional[str]] = mapped_column(String(16), nullable=True, default="jpeg")
    file_source: Mapped[Optional[str]] = mapped_column(
        String(32), nullable=True, default="local_camera"
    )
    hash_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    media_attributes: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    capture_metadata: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    xbee_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    xbee_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("FALSE"))
    xbee_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    xbee_last_attempt_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    xbee_sent_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    xbee_last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    xbee_last_task_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP"), nullable=False
    )


class Alarm(Base):
    """Alarm events that can be delivered via XBee."""

    __tablename__ = "alarms"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    description: Mapped[str] = mapped_column(Text, nullable=False)
    alarm_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    project: Mapped[str] = mapped_column(String(32), nullable=False, default="adam")
    alarm_metadata: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    device_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    firmware_version: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    xbee_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    xbee_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("FALSE"))
    xbee_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    xbee_last_attempt_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    xbee_sent_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    xbee_last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    xbee_last_task_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP"), nullable=False
    )

    __table_args__ = (
        Index("idx_alarms_alarm_at", "alarm_at"),
        Index("idx_alarms_xbee_status", "xbee_status"),
        Index("idx_alarms_xbee_sent_at", "xbee_sent_at"),
    )
