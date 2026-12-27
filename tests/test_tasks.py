from datetime import timedelta

from sqlalchemy import update

from app.db import session_scope
from app.models import Payment, utcnow
from app.tasks import backoff_seconds, requeue_stuck_payments, submit_payment
from tests.conftest import create


def _payment(client, payment_id):
    return client.get(f"/v1/payments/{payment_id}").json()


def test_temporary_provider_errors_are_retried(client, provider):
    provider.fail_times = 2
    payment_id = create(client).json()["id"]

    assert _payment(client, payment_id)["status"] == "SUBMITTED"
    assert len(provider.calls) == 3  # two failures, then success
    # Every attempt used the same key, so the provider can't pay twice.
    assert {c["payment_id"] for c in provider.calls} == {payment_id}


def test_gives_up_after_max_retries_and_marks_failed(client, provider):
    provider.always_fail = True
    payment_id = create(client).json()["id"]

    payment = _payment(client, payment_id)
    assert payment["status"] == "FAILED"
    assert payment["failure_reason"] == "provider unavailable after 6 attempts"
    assert len(provider.calls) == 6  # first try + 5 retries


def test_rejection_is_not_retried_and_reason_is_masked(client, provider):
    provider.reject = True
    payment_id = create(client).json()["id"]

    payment = _payment(client, payment_id)
    assert payment["status"] == "FAILED"
    assert len(provider.calls) == 1
    assert "01712345678" not in payment["failure_reason"]
    assert "017****5678" in payment["failure_reason"]


def test_submit_task_is_safe_to_run_twice(client, provider):
    payment_id = create(client).json()["id"]
    assert submit_payment.delay(payment_id).get() == "skipped"
    assert len(provider.calls) == 1


def test_sweeper_requeues_only_stuck_pending_payments(client, provider):
    from app.api import v1

    def broker_down(*_args):
        raise ConnectionError("broker unreachable")

    original = v1.submit_payment.delay
    v1.submit_payment.delay = broker_down  # both payments get stored but never queued
    try:
        stuck_id = create(client, key="stuck-key-01").json()["id"]
        fresh_id = create(client, key="fresh-key-01").json()["id"]
    finally:
        v1.submit_payment.delay = original

    with session_scope() as db:
        db.execute(update(Payment).where(Payment.id == stuck_id).values(updated_at=utcnow() - timedelta(minutes=10)))

    assert requeue_stuck_payments() == 1
    assert _payment(client, stuck_id)["status"] == "SUBMITTED"
    assert _payment(client, fresh_id)["status"] == "PENDING"


def test_backoff_grows_exponentially_and_is_capped():
    # `backoff_seconds` was imported at module load, so this is the real function,
    # not the zero-wait stub the test fixture installs.
    for retries, ceiling in [(0, 2), (1, 4), (2, 8), (3, 16), (10, 60)]:
        waits = [backoff_seconds(retries, base=2, cap=60) for _ in range(200)]
        assert all(0 <= w <= ceiling for w in waits)
        assert max(waits) > ceiling / 2  # jitter actually spreads across the range
