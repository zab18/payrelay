import enum
import uuid
from datetime import UTC, datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Enum, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(UTC)


class PaymentStatus(enum.StrEnum):
    PENDING = "PENDING"  # accepted by us, not yet accepted by the provider
    SUBMITTED = "SUBMITTED"  # provider accepted it; waiting for the async callback
    SUCCEEDED = "SUCCEEDED"  # final
    FAILED = "FAILED"  # final


# Only these states may still change. Final states are never overwritten.
OPEN_STATUSES = (PaymentStatus.PENDING, PaymentStatus.SUBMITTED)


class Channel(enum.StrEnum):
    """Where a payment is delivered."""

    BKASH = "BKASH"
    NAGAD = "NAGAD"
    UPAY = "UPAY"
    ROCKET = "ROCKET"
    BANK = "BANK"


WALLET_CHANNELS = (Channel.BKASH, Channel.NAGAD, Channel.UPAY, Channel.ROCKET)


class Employee(Base):
    """A saved payee: entered once, paid many times through bulk payments."""

    __tablename__ = "employees"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    name: Mapped[str] = mapped_column(String(100))
    channel: Mapped[str] = mapped_column(String(16))
    # Wallet channels use msisdn; BANK uses the three bank fields.
    msisdn: Mapped[str | None] = mapped_column(String(15), default=None)
    bank_name: Mapped[str | None] = mapped_column(String(100), default=None)
    bank_account: Mapped[str | None] = mapped_column(String(20), default=None)
    routing_number: Mapped[str | None] = mapped_column(String(9), default=None)
    salary_minor: Mapped[int | None] = mapped_column(BigInteger, default=None)
    # Removing an employee only hides them, so past payments still point at a real row.
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class PayoutBatch(Base):
    """One bulk instruction ("December salary") that created many payments at once."""

    __tablename__ = "payout_batches"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    # Clicking "send" twice (or a network retry) returns the same batch instead of paying everyone twice.
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True)
    title: Mapped[str] = mapped_column(String(100))
    created_by: Mapped[str] = mapped_column(String(64))
    payment_count: Mapped[int] = mapped_column(Integer)
    total_minor: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Payment(Base):
    __tablename__ = "payments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    # The unique constraint is the real idempotency guarantee; Redis is only the fast path.
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    msisdn: Mapped[str | None] = mapped_column(String(15), nullable=True)
    # Destination details are copied from the employee when the payment is created, so
    # editing an employee later never changes where an earlier payment went.
    channel: Mapped[str | None] = mapped_column(String(16), default=None)  # None = wallet via /v1 API
    payee_name: Mapped[str | None] = mapped_column(String(100), default=None)
    bank_name: Mapped[str | None] = mapped_column(String(100), default=None)
    bank_account: Mapped[str | None] = mapped_column(String(20), default=None)
    routing_number: Mapped[str | None] = mapped_column(String(9), default=None)
    batch_id: Mapped[str | None] = mapped_column(ForeignKey("payout_batches.id"), index=True, default=None)
    employee_id: Mapped[str | None] = mapped_column(ForeignKey("employees.id"), default=None)
    # Money is stored as an integer number of paisa, never as a float.
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    status: Mapped[PaymentStatus] = mapped_column(
        Enum(PaymentStatus, native_enum=False, length=16), default=PaymentStatus.PENDING, index=True
    )
    provider_ref: Mapped[str | None] = mapped_column(String(64), unique=True, default=None)
    failure_reason: Mapped[str | None] = mapped_column(String(255), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class CallbackEvent(Base):
    """Every provider callback we have processed.

    Providers re-send callbacks they think we missed, so the primary key on event_id
    turns a duplicate delivery into a no-op.
    """

    __tablename__ = "callback_events"

    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    payment_id: Mapped[str] = mapped_column(ForeignKey("payments.id"), index=True)
    status: Mapped[str] = mapped_column(String(16))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
