from __future__ import annotations

import logging
import os

import redis

logger = logging.getLogger(__name__)

_REDIS_CLIENT: redis.Redis | None = None
_RELEASE_LOCK_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)
_REFRESH_LOCK_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
)


def get_redis_client() -> redis.Redis | None:
    global _REDIS_CLIENT
    if _REDIS_CLIENT is not None:
        return _REDIS_CLIENT
    redis_url = (
        os.getenv("REDIS_URL")
        or os.getenv("CELERY_BROKER_URL")
        or "redis://localhost:6379/0"
    )
    try:
        _REDIS_CLIENT = redis.Redis.from_url(redis_url, decode_responses=True)
    except Exception as exc:
        logger.warning("No se pudo inicializar Redis (%s): %s", redis_url, exc)
        _REDIS_CLIENT = None
    return _REDIS_CLIENT


def acquire_distributed_lock(
    key: str,
    token: str,
    *,
    ttl_sec: int,
    busy_log_message: str | None = None,
) -> bool:
    client = get_redis_client()
    if client is None:
        logger.info("Redis no disponible; continuando sin lock distribuido para %s.", key)
        return True
    try:
        acquired = bool(client.set(key, token, nx=True, ex=max(1, int(ttl_sec))))
    except Exception as exc:
        logger.warning("No se pudo adquirir lock distribuido %s: %s", key, exc)
        return True
    if not acquired and busy_log_message:
        logger.info("%s", busy_log_message)
    return acquired


def refresh_distributed_lock(key: str, token: str, *, ttl_sec: int) -> None:
    client = get_redis_client()
    if client is None:
        return
    try:
        client.eval(_REFRESH_LOCK_SCRIPT, 1, key, token, max(1, int(ttl_sec)))
    except Exception as exc:
        logger.warning("No se pudo refrescar lock distribuido %s: %s", key, exc)


def release_distributed_lock(key: str, token: str) -> None:
    client = get_redis_client()
    if client is None:
        return
    try:
        client.eval(_RELEASE_LOCK_SCRIPT, 1, key, token)
    except Exception as exc:
        logger.warning("No se pudo liberar lock distribuido %s: %s", key, exc)
