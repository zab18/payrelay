"""Idempotency keys for POST /v1/payments.

A client that times out will retry. Without idempotency that retry could pay the same
person twice. The client sends an Idempotency-Key header; the same key always maps to the
same payment.

Two layers:
  1. Redis SET NX: a fast lock so two concurrent requests with the same key don't both
     do the work, and a fast lookup for replays.
  2. A UNIQUE constraint on payments.idempotency_key: the real guarantee. It still holds
     if Redis is flushed or down.
"""

import hashlib
import json
import logging

import redis

from app.config import get_settings

logger = logging.getLogger(__name__)

IN_PROGRESS = "IN_PROGRESS"


def _key(idempotency_key: str) -> str:
    return f"payrelay:idem:{idempotency_key}"


def request_fingerprint(msisdn: str, amount_minor: int, currency: str) -> str:
    """Hash of the request body, so reusing a key with a *different* body can be rejected."""
    canonical = json.dumps({"msisdn": msisdn, "amount_minor": amount_minor, "currency": currency}, sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def try_acquire(r: redis.Redis, idempotency_key: str) -> str | None:
    """Return None if this request now owns the key, else the stored value
    (IN_PROGRESS while another request is working on it, or the payment id once done)."""
    ttl = get_settings().idempotency_ttl_seconds
    try:
        for _ in range(2):
            if r.set(_key(idempotency_key), IN_PROGRESS, nx=True, ex=ttl):
                return None
            value = r.get(_key(idempotency_key))
            if value is not None:
                return value
        return IN_PROGRESS
    except redis.RedisError:
        # Degrade gracefully: the database unique constraint still protects us.
        logger.warning("idempotency cache unavailable; relying on database constraint")
        return None


def complete(r: redis.Redis, idempotency_key: str, payment_id: str) -> None:
    try:
        r.set(_key(idempotency_key), payment_id, ex=get_settings().idempotency_ttl_seconds)
    except redis.RedisError:
        logger.warning("could not record idempotency result", extra={"payment_id": payment_id})


def release(r: redis.Redis, idempotency_key: str) -> None:
    try:
        r.delete(_key(idempotency_key))
    except redis.RedisError:
        logger.warning("could not release idempotency key")
