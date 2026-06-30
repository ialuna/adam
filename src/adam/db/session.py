"""SQLAlchemy session factories."""
from __future__ import annotations

import logging
import os
import time
from collections.abc import Iterator

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from .config import get_database_url

logger = logging.getLogger(__name__)

DATABASE_URL = get_database_url()

engine = create_engine(DATABASE_URL, echo=False, pool_pre_ping=True, future=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)

_ENGINE_PID = os.getpid()
_DB_INIT_PID: int | None = None
_DB_INIT_FAILURE_PID: int | None = None
_DB_INIT_FAILURE_AT: float | None = None
_DB_INIT_RETRY_INTERVAL_SEC = max(float(os.getenv("DB_INIT_RETRY_INTERVAL_SEC", "60")), 0.0)


def _ensure_engine_is_usable() -> None:
    """Dispose pooled connections after a fork to avoid cross-process reuse."""
    global _ENGINE_PID, _DB_INIT_PID, _DB_INIT_FAILURE_PID, _DB_INIT_FAILURE_AT
    current_pid = os.getpid()
    if current_pid == _ENGINE_PID:
        return
    _ENGINE_PID = current_pid
    _DB_INIT_PID = None
    _DB_INIT_FAILURE_PID = None
    _DB_INIT_FAILURE_AT = None
    try:
        engine.dispose()
    except Exception:  # pragma: no cover
        logger.exception("No se pudo resetear el pool de SQLAlchemy tras fork (pid=%s)", current_pid)


_SCHEMA_STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE image_captures ADD COLUMN IF NOT EXISTS device_id varchar(128)",
    "ALTER TABLE image_captures ADD COLUMN IF NOT EXISTS firmware_version varchar(64)",
    "ALTER TABLE image_captures ADD COLUMN IF NOT EXISTS file_format text DEFAULT 'jpeg'",
    "ALTER TABLE image_captures ADD COLUMN IF NOT EXISTS file_source text DEFAULT 'local_camera'",
    "ALTER TABLE image_captures ADD COLUMN IF NOT EXISTS hash_sha256 varchar(64)",
    "ALTER TABLE image_captures ADD COLUMN IF NOT EXISTS media_attributes jsonb",
    "ALTER TABLE image_captures ADD COLUMN IF NOT EXISTS xbee_status varchar(32)",
    "ALTER TABLE image_captures ADD COLUMN IF NOT EXISTS xbee_confirmed boolean DEFAULT FALSE",
    "ALTER TABLE image_captures ADD COLUMN IF NOT EXISTS xbee_attempts integer DEFAULT 0",
    "ALTER TABLE image_captures ADD COLUMN IF NOT EXISTS xbee_last_attempt_at timestamptz",
    "ALTER TABLE image_captures ADD COLUMN IF NOT EXISTS xbee_sent_at timestamptz",
    "ALTER TABLE image_captures ADD COLUMN IF NOT EXISTS xbee_last_error text",
    "ALTER TABLE image_captures ADD COLUMN IF NOT EXISTS xbee_last_task_id varchar(128)",
    "CREATE INDEX IF NOT EXISTS idx_image_captures_hash_sha256 ON image_captures (hash_sha256)",
    "CREATE INDEX IF NOT EXISTS idx_image_captures_xbee_status ON image_captures (xbee_status)",
    "CREATE INDEX IF NOT EXISTS idx_image_captures_xbee_sent_at ON image_captures (xbee_sent_at)",
)


def get_db_session() -> Iterator[Session]:
    """FastAPI dependency that yields a DB session."""
    _ensure_engine_is_usable()
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _apply_schema_updates() -> None:
    """Apply lightweight schema updates when Alembic is not present."""
    _ensure_engine_is_usable()
    with engine.begin() as conn:
        for statement in _SCHEMA_STATEMENTS:
            conn.execute(text(statement))


def init_db() -> bool:
    """Create database tables if they do not exist."""
    try:
        from . import models  # Import lazily to avoid circular dependencies

        _ensure_engine_is_usable()
        models.Base.metadata.create_all(bind=engine)
        _apply_schema_updates()
        return True
    except Exception as exc:
        logger.warning("No se pudo inicializar la base de datos: %s", exc)
        return False


def ensure_db_initialized() -> bool:
    """Initialize schema once per process (safe under Celery prefork)."""
    global _DB_INIT_PID, _DB_INIT_FAILURE_PID, _DB_INIT_FAILURE_AT
    _ensure_engine_is_usable()
    current_pid = os.getpid()
    if _DB_INIT_PID == current_pid:
        return True
    if (
        _DB_INIT_FAILURE_PID == current_pid
        and _DB_INIT_FAILURE_AT is not None
        and _DB_INIT_RETRY_INTERVAL_SEC > 0
        and (time.monotonic() - _DB_INIT_FAILURE_AT) < _DB_INIT_RETRY_INTERVAL_SEC
    ):
        return False
    if init_db():
        _DB_INIT_PID = current_pid
        _DB_INIT_FAILURE_PID = None
        _DB_INIT_FAILURE_AT = None
        return True
    _DB_INIT_FAILURE_PID = current_pid
    _DB_INIT_FAILURE_AT = time.monotonic()
    return False
