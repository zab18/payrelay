"""Celery tasks.

With acks_late a task can run more than once (worker crash, redelivery, the sweeper), so
each task is idempotent: running it twice has the same effect as running it once.
State changes use compare-and-set UPDATEs ("... WHERE status IN (open states)") instead of
read-modify-write, so two workers racing on the same payment can't overwrite each other.
"""

import logging
import random
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, OperationalError

from app.celery_app import celery_app
from app.config import get_settings
from app.db import session_scope
from app.masking import mask_text
from app.models import OPEN_STATUSES, CallbackEvent, Payment, PaymentStatus, utcnow
from app.provider import ProviderRejectedError, ProviderTemporaryError, get_provider_client
from app.redis_client import get_redis
from app.schemas import ProviderCallback
from app.status_cache import cache_status

logger = logging.getLogger(__name__)


def backoff_seconds(retries: int, base: float, cap: float) -> float:
    """Exponential backoff with full jitter.

    The ceiling doubles each attempt (2s, 4s, 8s, ... up to the cap), and the actual wait is
    random below that ceiling. The randomness stops hundreds of failed tasks from all hitting
    a recovering provider at the same instant.
    """
    return random.uniform(0, min(cap, base * (2**retries)))


# --- submit a payment to the provider -------------------------------------------------------


@celery_app.task(bind=True, name="payrelay.submit_payment", max_retries=None)
def submit_payment(self, payment_id: str) -> str:
    settings = get_settings()
    log = {"payment_id": payment_id, "attempt": self.request.retries + 1, "task": "submit_payment"}

    with session_scope() as db:
        payment = db.get(Payment, payment_id)
        if payment is None:
            logger.error("payment not found; dropping task", extra=log)
            return "missing"
        if payment.status != PaymentStatus.PENDING:
            # Already handled by an earlier run of this task. Safe no-op.
            logger.info("payment already %s; nothing to do", payment.status.value, extra=log)
            return "skipped"
        msisdn, amount_minor, currency = payment.msisdn, payment.amount_minor, payment.currency
        channel = payment.channel or "BKASH"
        bank = (
            {
                "bank_name": payment.bank_name,
                "account_number": payment.bank_account,
                "routing_number": payment.routing_number,
                "account_name": payment.payee_name,
            }
            if payment.bank_account
            else None
        )

    # The provider call happens outside any DB transaction, so a slow provider never
    # holds a database connection or row lock.
    try:
        provider_ref = get_provider_client().submit_disbursement(
            payment_id=payment_id,
            msisdn=msisdn,
            amount_minor=amount_minor,
            currency=currency,
            callback_url=settings.callback_url,
            channel=channel,
            bank=bank,
        )
    except ProviderRejectedError as exc:
        logger.warning("provider rejected payment: %s", exc, extra=log)
        _finalise(payment_id, PaymentStatus.FAILED, reason=str(exc))
        return "rejected"
    except ProviderTemporaryError as exc:
        if self.request.retries >= settings.submit_max_retries:
            logger.error("giving up after %d attempts: %s", self.request.retries + 1, exc, extra=log)
            _finalise(
                payment_id,
                PaymentStatus.FAILED,
                reason=f"provider unavailable after {self.request.retries + 1} attempts",
            )
            return "gave_up"
        countdown = backoff_seconds(
            self.request.retries, settings.retry_backoff_base_seconds, settings.retry_backoff_max_seconds
        )
        _touch(payment_id)  # tells the stuck-payment sweeper this one is still being worked on
        logger.warning("provider error: %s; retrying in %.1fs", exc, countdown, extra=log)
        raise self.retry(exc=exc, countdown=countdown) from exc

    _mark_submitted(payment_id, provider_ref)
    logger.info("payment submitted to provider", extra=log)
    return "submitted"


def _mark_submitted(payment_id: str, provider_ref: str) -> None:
    with session_scope() as db:
        result = db.execute(
            update(Payment)
            .where(Payment.id == payment_id, Payment.status == PaymentStatus.PENDING)
            .values(status=PaymentStatus.SUBMITTED, provider_ref=provider_ref, updated_at=utcnow())
        )
        if result.rowcount:
            status = PaymentStatus.SUBMITTED
        else:
            # The provider's callback arrived first and already set a final status.
            # Keep that status; just record the reference if it's missing.
            db.execute(
                update(Payment)
                .where(Payment.id == payment_id, Payment.provider_ref.is_(None))
                .values(provider_ref=provider_ref)
            )
            status = db.scalar(select(Payment.status).where(Payment.id == payment_id))
    cache_status(get_redis(), payment_id, status)


def _finalise(payment_id: str, status: PaymentStatus, reason: str | None = None) -> None:
    with session_scope() as db:
        result = db.execute(
            update(Payment)
            .where(Payment.id == payment_id, Payment.status.in_(OPEN_STATUSES))
            .values(status=status, failure_reason=mask_text(reason)[:255] if reason else None, updated_at=utcnow())
        )
    if result.rowcount:
        cache_status(get_redis(), payment_id, status)


def _touch(payment_id: str) -> None:
    with session_scope() as db:
        db.execute(update(Payment).where(Payment.id == payment_id).values(updated_at=utcnow()))


# --- process the provider's async callback ---------------------------------------------------


@celery_app.task(
    bind=True,
    name="payrelay.process_callback",
    autoretry_for=(OperationalError,),  # database briefly unavailable
    retry_backoff=True,
    retry_backoff_max=60,
    retry_jitter=True,
    max_retries=10,
)
def process_callback(self, event: dict) -> str:
    cb = ProviderCallback.model_validate(event)
    log = {"payment_id": cb.payment_id, "event_id": cb.event_id, "task": "process_callback"}
    new_status = PaymentStatus(cb.status)

    try:
        with session_scope() as db:
            if db.get(Payment, cb.payment_id) is None:
                logger.error("callback for unknown payment; ignoring", extra=log)
                return "unknown_payment"
            # Record the event and apply it in ONE transaction. If this event_id was already
            # processed, the insert fails and nothing else happens.
            db.add(CallbackEvent(event_id=cb.event_id, payment_id=cb.payment_id, status=cb.status))
            db.flush()
            result = db.execute(
                update(Payment)
                .where(Payment.id == cb.payment_id, Payment.status.in_(OPEN_STATUSES))
                .values(
                    status=new_status,
                    provider_ref=func.coalesce(Payment.provider_ref, cb.provider_ref),
                    failure_reason=mask_text(cb.reason)[:255] if cb.reason else None,
                    updated_at=utcnow(),
                )
            )
    except IntegrityError:
        logger.info("duplicate callback ignored", extra=log)
        return "duplicate"

    if not result.rowcount:
        logger.warning("payment already final; callback recorded, status unchanged", extra=log)
        return "already_final"

    cache_status(get_redis(), cb.payment_id, new_status)
    logger.info("payment %s", new_status.value.lower(), extra=log)
    return "applied"


# --- sweeper: re-queue payments whose task was lost ------------------------------------------


@celery_app.task(name="payrelay.requeue_stuck_payments")
def requeue_stuck_payments(limit: int = 100) -> int:
    """Safety net, run every minute by Celery beat.

    If the broker was down when the API tried to enqueue a payment, the payment row exists
    but no task does. This finds PENDING payments nobody has touched for a while and queues
    them again. Because submit_payment is idempotent, re-queuing is always safe.
    """
    cutoff = utcnow() - timedelta(seconds=get_settings().stuck_payment_after_seconds)
    with session_scope() as db:
        ids = db.scalars(
            select(Payment.id)
            .where(Payment.status == PaymentStatus.PENDING, Payment.updated_at < cutoff)
            .order_by(Payment.created_at)
            .limit(limit)
        ).all()
    for payment_id in ids:
        submit_payment.delay(payment_id)
    if ids:
        logger.warning("re-queued %d stuck payments", len(ids))
    return len(ids)
