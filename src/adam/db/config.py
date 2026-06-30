"""Configuration helpers for the database and storage paths."""
from __future__ import annotations

import logging
import os
import socket
from pathlib import Path

logger = logging.getLogger(__name__)


def _resolve_postgres_host(host: str) -> str:
    """Fallback to localhost when the compose-only hostname is unavailable."""
    normalized_host = (host or "").strip() or "postgres"
    if normalized_host != "postgres":
        return normalized_host
    try:
        socket.getaddrinfo(normalized_host, None)
        return normalized_host
    except socket.gaierror:
        logger.warning(
            "POSTGRES_HOST=%s no resuelve en este entorno. Usando localhost.",
            normalized_host,
        )
        return "localhost"


def get_database_url() -> str:
    """Build the SQLAlchemy database URL using env vars or sensible defaults."""
    env_url = os.getenv("DATABASE_URL")
    if env_url:
        return env_url

    user = os.getenv("POSTGRES_USER", "adam")
    password = os.getenv("POSTGRES_PASSWORD", "adam")
    host = _resolve_postgres_host(os.getenv("POSTGRES_HOST", "postgres"))
    port = os.getenv("POSTGRES_PORT", "5432")
    database = os.getenv("POSTGRES_DB", "adam")

    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


def get_image_storage_dir() -> Path:
    """Return the directory where Celery persists still images."""
    for env_var in ("IMAGE_STORAGE_DIR", "CAPTURE_OUTPUT_DIR"):
        path_value = os.getenv(env_var)
        if path_value:
            return Path(path_value)

    # Default fallback to the repo-local tmp directory.
    return Path(__file__).resolve().parents[1] / "tmp"
