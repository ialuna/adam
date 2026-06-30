"""Repository helpers for working with image capture metadata."""
from __future__ import annotations

import datetime as dt
from typing import Optional
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import models
from .schemas import AlarmCreate, ImageCaptureCreate


class ImageCaptureRepository:
    """CRUD helper responsible for image capture persistence."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def create(self, data: ImageCaptureCreate) -> models.ImageCapture:
        capture = models.ImageCapture(
            filename=data.filename,
            relative_path=str(data.relative_path),
            absolute_path=str(data.absolute_path),
            captured_at=data.captured_at,
            capture_task_id=data.capture_task_id,
            camera_id=data.camera_id,
            device_id=data.device_id,
            firmware_version=data.firmware_version,
            quality=data.quality,
            file_format=data.file_format,
            file_source=data.file_source,
            hash_sha256=data.hash_sha256,
            media_attributes=data.media_attributes,
            capture_metadata=data.capture_metadata,
        )
        self.session.add(capture)
        self.session.commit()
        self.session.refresh(capture)
        return capture

    def get(self, capture_id: UUID) -> Optional[models.ImageCapture]:
        stmt = select(models.ImageCapture).where(models.ImageCapture.id == capture_id)
        return self.session.execute(stmt).scalar_one_or_none()

    def list(
        self,
        *,
        offset: int = 0,
        limit: int = 50,
        camera_id: Optional[str] = None,
        start_date: Optional[dt.datetime] = None,
        end_date: Optional[dt.datetime] = None,
    ) -> list[models.ImageCapture]:
        stmt = select(models.ImageCapture).order_by(models.ImageCapture.captured_at.desc())
        stmt = self._apply_filters(stmt, camera_id=camera_id, start_date=start_date, end_date=end_date)
        stmt = stmt.offset(offset).limit(limit)
        return list(self.session.execute(stmt).scalars())

    def count(
        self,
        *,
        camera_id: Optional[str] = None,
        start_date: Optional[dt.datetime] = None,
        end_date: Optional[dt.datetime] = None,
    ) -> int:
        stmt = select(func.count(models.ImageCapture.id))
        stmt = self._apply_filters(stmt, camera_id=camera_id, start_date=start_date, end_date=end_date)
        return self.session.execute(stmt).scalar_one()

    @staticmethod
    def _apply_filters(stmt, *, camera_id, start_date, end_date):
        if camera_id:
            stmt = stmt.where(models.ImageCapture.camera_id == camera_id)
        if start_date:
            stmt = stmt.where(models.ImageCapture.captured_at >= start_date)
        if end_date:
            stmt = stmt.where(models.ImageCapture.captured_at <= end_date)
        return stmt


class AlarmRepository:
    """CRUD helper responsible for alarm persistence."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def create(self, data: AlarmCreate) -> models.Alarm:
        alarm = models.Alarm(
            description=data.description,
            alarm_at=data.alarm_at,
            project=data.project,
            alarm_metadata=data.alarm_metadata,
            device_id=data.device_id,
            firmware_version=data.firmware_version,
        )
        self.session.add(alarm)
        self.session.commit()
        self.session.refresh(alarm)
        return alarm

    def get(self, alarm_id: UUID) -> Optional[models.Alarm]:
        stmt = select(models.Alarm).where(models.Alarm.id == alarm_id)
        return self.session.execute(stmt).scalar_one_or_none()

    def list(
        self,
        *,
        offset: int = 0,
        limit: int = 50,
        project: Optional[str] = None,
        start_date: Optional[dt.datetime] = None,
        end_date: Optional[dt.datetime] = None,
    ) -> list[models.Alarm]:
        stmt = select(models.Alarm).order_by(models.Alarm.alarm_at.desc())
        stmt = self._apply_filters(stmt, project=project, start_date=start_date, end_date=end_date)
        stmt = stmt.offset(offset).limit(limit)
        return list(self.session.execute(stmt).scalars())

    def count(
        self,
        *,
        project: Optional[str] = None,
        start_date: Optional[dt.datetime] = None,
        end_date: Optional[dt.datetime] = None,
    ) -> int:
        stmt = select(func.count(models.Alarm.id))
        stmt = self._apply_filters(stmt, project=project, start_date=start_date, end_date=end_date)
        return self.session.execute(stmt).scalar_one()

    @staticmethod
    def _apply_filters(stmt, *, project, start_date, end_date):
        if project:
            stmt = stmt.where(models.Alarm.project == project)
        if start_date:
            stmt = stmt.where(models.Alarm.alarm_at >= start_date)
        if end_date:
            stmt = stmt.where(models.Alarm.alarm_at <= end_date)
        return stmt
