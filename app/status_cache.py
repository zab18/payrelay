"""Pending-state cache in Redis.

Clients poll payment status a lot while a payment is in flight. Answering those polls from
Redis keeps that load off the database. The database stays the source of truth: every write
goes there first, and if Redis is down we simply fall back to it.
"""

import logging

import redis

from app.config import get_settings
from app.models import PaymentStatus

logger = logging.getLogger(__name__)


def _key(payment_id: str) -> str:
    return f"payrelay:payment:{payment_id}:status"


def cache_status(r: redis.Redis, payment_id: str, status: PaymentStatus) -> None:
    try:
        r.set(_key(payment_id), status.value, ex=get_settings().status_cache_ttl_seconds)
    except redis.RedisError:
        logger.warning("status cache write failed; continuing", extra={"payment_id": payment_id})


def get_cached_status(r: redis.Redis, payment_id: str) -> PaymentStatus | None:
    try:
        value = r.get(_key(payment_id))
    except redis.RedisError:
        logger.warning("status cache read failed; using database", extra={"payment_id": payment_id})
        return None
    return PaymentStatus(value) if value else None
