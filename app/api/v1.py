import logging
from decimal import Decimal
from typing import Annotated

import redis
from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app import idempotency
from app.config import get_settings
from app.db import get_db
from app.errors import APIError
from app.masking import mask_account, mask_msisdn
from app.metrics import CALLBACKS_RECEIVED, ENQUEUE_FAILURES, IDEMPOTENT_REPLAYS, PAYMENTS_CREATED
from app.models import Payment
from app.redis_client import get_redis
from app.schemas import (
    Accepted,
    ErrorResponse,
    PaymentCreate,
    PaymentOut,
    PaymentStatusOut,
    ProviderCallback,
)
from app.security import verify_signature
from app.status_cache import cache_status, get_cached_status
from app.tasks import process_callback, submit_payment

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1")

ERR = {"model": ErrorResponse}


def to_minor_units(amount: Decimal) -> int:
    return int(amount * 100)


def to_out(p: Payment) -> PaymentOut:
    return PaymentOut(
        id=p.id,
        status=p.status,
        msisdn=mask_msisdn(p.msisdn) if p.msisdn else mask_account(p.bank_account or ""),
        amount=f"{Decimal(p.amount_minor) / 100:.2f}",
        currency=p.currency,
        provider_ref=p.provider_ref,
        failure_reason=p.failure_reason,
        created_at=p.created_at,
        updated_at=p.updated_at,
    )


def _replay(payment: Payment, fingerprint: str, response: Response) -> PaymentOut:
    if payment.request_hash != fingerprint:
        raise APIError(
            422,
            "IDEMPOTENCY_KEY_REUSED",
            "This Idempotency-Key was already used with a different request body.",
        )
    IDEMPOTENT_REPLAYS.inc()
    response.status_code = 200
    response.headers["Idempotent-Replayed"] = "true"
    return to_out(payment)


@router.post(
    "/payments",
    tags=["payments"],
    status_code=202,
    response_model=PaymentOut,
    summary="Create a disbursement to a mobile wallet",
    description=(
        "Accepts the payment and processes it asynchronously. Send a unique `Idempotency-Key` "
        "per payment; retrying with the same key returns the original payment (HTTP 200) "
        "instead of paying twice."
    ),
    responses={
        200: {"model": PaymentOut, "description": "Replay of an earlier request with the same key"},
        409: {**ERR, "description": "Same key is still being processed"},
        422: {**ERR, "description": "Invalid body, or key reused with a different body"},
    },
)
def create_payment(
    body: PaymentCreate,
    response: Response,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=64)],
    db: Annotated[Session, Depends(get_db)],
    r: Annotated[redis.Redis, Depends(get_redis)],
) -> PaymentOut:
    amount_minor = to_minor_units(body.amount)
    fingerprint = idempotency.request_fingerprint(body.msisdn, amount_minor, body.currency)

    held = idempotency.try_acquire(r, idempotency_key)
    if held == idempotency.IN_PROGRESS:
        raise APIError(409, "REQUEST_IN_PROGRESS", "A request with this Idempotency-Key is in progress; retry shortly.")
    if held is not None:
        payment = db.get(Payment, held)
        if payment is not None:
            return _replay(payment, fingerprint, response)

    # This request owns the key. The database is still checked: Redis may have been flushed.
    try:
        existing = db.scalar(select(Payment).where(Payment.idempotency_key == idempotency_key))
        if existing is None:
            payment = Payment(
                idempotency_key=idempotency_key,
                request_hash=fingerprint,
                msisdn=body.msisdn,
                amount_minor=amount_minor,
                currency=body.currency,
            )
            db.add(payment)
            try:
                db.commit()  # commit BEFORE enqueueing, so the worker can see the row
            except IntegrityError as exc:
                db.rollback()  # another API instance inserted the same key first
                existing = db.scalar(select(Payment).where(Payment.idempotency_key == idempotency_key))
                if existing is None:
                    raise APIError(
                        409, "REQUEST_IN_PROGRESS", "Concurrent request with this key; retry shortly."
                    ) from exc
    except Exception:
        idempotency.release(r, idempotency_key)
        raise

    if existing is not None:
        idempotency.complete(r, idempotency_key, existing.id)
        return _replay(existing, fingerprint, response)

    idempotency.complete(r, idempotency_key, payment.id)
    cache_status(r, payment.id, payment.status)
    PAYMENTS_CREATED.inc()
    try:
        submit_payment.delay(payment.id)
    except Exception:
        # The payment is safely stored as PENDING; the sweeper task will queue it later.
        ENQUEUE_FAILURES.labels(task="submit_payment").inc()
        logger.exception("could not enqueue payment; sweeper will retry", extra={"payment_id": payment.id})
    return to_out(payment)


@router.get(
    "/payments/{payment_id}",
    tags=["payments"],
    response_model=PaymentOut,
    responses={404: ERR},
)
def get_payment(payment_id: str, db: Annotated[Session, Depends(get_db)]) -> PaymentOut:
    payment = db.get(Payment, payment_id)
    if payment is None:
        raise APIError(404, "PAYMENT_NOT_FOUND", "No payment with this id.")
    return to_out(payment)


@router.get(
    "/payments/{payment_id}/status",
    tags=["payments"],
    response_model=PaymentStatusOut,
    summary="Lightweight status poll (served from Redis when possible)",
    responses={404: ERR},
)
def get_payment_status(
    payment_id: str,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    r: Annotated[redis.Redis, Depends(get_redis)],
) -> PaymentStatusOut:
    status = get_cached_status(r, payment_id)
    response.headers["X-Cache"] = "HIT" if status else "MISS"
    if status is None:
        payment = db.get(Payment, payment_id)
        if payment is None:
            raise APIError(404, "PAYMENT_NOT_FOUND", "No payment with this id.")
        status = payment.status
        cache_status(r, payment_id, status)
    return PaymentStatusOut(id=payment_id, status=status)


@router.post(
    "/callbacks/provider",
    tags=["callbacks"],
    status_code=202,
    response_model=Accepted,
    summary="Async result callback from the MFS provider (HMAC-signed)",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": ProviderCallback.model_json_schema()}},
        }
    },
    responses={
        401: ERR,
        # Explicit, because Python 3.13 renamed 422's default phrase ("Unprocessable Entity" ->
        # "Unprocessable Content") and the contract snapshot must not depend on the Python version.
        422: {**ERR, "description": "Body does not match the callback schema"},
        503: {**ERR, "description": "Queue unavailable; provider should retry"},
    },
)
async def provider_callback(
    request: Request,
    x_signature: Annotated[str | None, Header(alias="X-Signature")] = None,
) -> Accepted:
    raw = await request.body()
    if not verify_signature(raw, x_signature, get_settings().callback_secret.get_secret_value()):
        CALLBACKS_RECEIVED.labels(result="bad_signature").inc()
        raise APIError(401, "INVALID_SIGNATURE", "Callback signature is missing or invalid.")
    try:
        event = ProviderCallback.model_validate_json(raw)
    except ValidationError as exc:
        CALLBACKS_RECEIVED.labels(result="invalid").inc()
        raise APIError(422, "INVALID_CALLBACK", "Callback body does not match the expected schema.") from exc

    # Acknowledge fast and do the work on the callbacks queue. If we can't enqueue, say so
    # with a 503 so the provider retries instead of thinking we've got it.
    try:
        await run_in_threadpool(process_callback.delay, event.model_dump())
    except Exception as exc:
        ENQUEUE_FAILURES.labels(task="process_callback").inc()
        logger.exception("could not enqueue callback", extra={"event_id": event.event_id})
        raise APIError(503, "QUEUE_UNAVAILABLE", "Could not accept the callback right now; please retry.") from exc

    CALLBACKS_RECEIVED.labels(result="accepted").inc()
    return Accepted()
