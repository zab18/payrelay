"""Employees and bulk payments (payroll) for the dashboard.

Employees are entered once with where to pay them (a wallet number or bank account) and a
default salary. A bulk payment ("batch") pays many of them with one instruction: it creates
one ordinary payment per employee in a single transaction, and each then goes through the
same worker → provider → callback pipeline as any other payment.
"""

import csv
import io
import logging
import re
import uuid
from decimal import Decimal, InvalidOperation
from typing import Annotated

import redis
from fastapi import APIRouter, Depends, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app import idempotency
from app.api.dashboard import DB, User, payment_view
from app.api.v1 import to_minor_units
from app.errors import APIError, error_payload
from app.metrics import ENQUEUE_FAILURES
from app.models import Channel, Employee, Payment, PaymentStatus, PayoutBatch
from app.redis_client import get_redis
from app.status_cache import cache_status
from app.tasks import submit_payment

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ui/api", include_in_schema=False)

MAX_AMOUNT = Decimal("500000")
WALLET_NUMBER = {
    Channel.BKASH: r"01[3-9]\d{8}",
    Channel.NAGAD: r"01[3-9]\d{8}",
    Channel.UPAY: r"01[3-9]\d{8}",
    Channel.ROCKET: r"01[3-9]\d{8,9}",  # Rocket numbers may carry a 12th check digit
}
CHANNEL_ALIASES = {c.value: c for c in Channel} | {"BANK TRANSFER": Channel.BANK}


def money(minor: int | None) -> str | None:
    return None if minor is None else f"{Decimal(minor) / 100:.2f}"


# --- employees -------------------------------------------------------------------------------


class EmployeeIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)
    channel: Channel
    msisdn: str | None = None
    bank_name: str | None = Field(default=None, max_length=100)
    bank_account: str | None = None
    routing_number: str | None = None
    salary: Decimal | None = Field(default=None, gt=0, le=MAX_AMOUNT, max_digits=12, decimal_places=2)

    @model_validator(mode="after")
    def _check_destination(self) -> "EmployeeIn":
        if self.channel == Channel.BANK:
            if not self.bank_name:
                raise ValueError("bank name is required for a bank transfer")
            if not re.fullmatch(r"\d{10,17}", self.bank_account or ""):
                raise ValueError("bank account number must be 10-17 digits")
            if not re.fullmatch(r"\d{9}", self.routing_number or ""):
                raise ValueError("routing number must be 9 digits")
            self.msisdn = None
        else:
            if not re.fullmatch(WALLET_NUMBER[self.channel], self.msisdn or ""):
                raise ValueError(f"{self.channel.value} number must be a mobile number like 01712345678")
            self.bank_name = self.bank_account = self.routing_number = None
        return self


def employee_out(e: Employee) -> dict:
    destination = e.msisdn if e.channel != Channel.BANK else f"{e.bank_name} · {e.bank_account}"
    return {
        "id": e.id,
        "name": e.name,
        "channel": e.channel,
        "msisdn": e.msisdn,
        "bank_name": e.bank_name,
        "bank_account": e.bank_account,
        "routing_number": e.routing_number,
        "salary": money(e.salary_minor),
        "destination": destination,
    }


def _apply(e: Employee, data: EmployeeIn) -> None:
    e.name = data.name
    e.channel = data.channel.value
    e.msisdn = data.msisdn
    e.bank_name = data.bank_name
    e.bank_account = data.bank_account
    e.routing_number = data.routing_number
    e.salary_minor = to_minor_units(data.salary) if data.salary is not None else None


def _get_employee(db, employee_id: str) -> Employee:
    e = db.get(Employee, employee_id)
    if e is None or not e.active:
        raise APIError(404, "EMPLOYEE_NOT_FOUND", "No employee with this id.")
    return e


@router.get("/employees")
def list_employees(_user: User, db: DB) -> list[dict]:
    rows = db.scalars(select(Employee).where(Employee.active.is_(True)).order_by(func.lower(Employee.name))).all()
    return [employee_out(e) for e in rows]


@router.post("/employees", status_code=201)
def create_employee(body: EmployeeIn, _user: User, db: DB) -> dict:
    e = Employee()
    _apply(e, body)
    db.add(e)
    db.flush()
    return employee_out(e)


@router.put("/employees/{employee_id}")
def update_employee(employee_id: str, body: EmployeeIn, _user: User, db: DB) -> dict:
    e = _get_employee(db, employee_id)
    _apply(e, body)
    db.flush()
    return employee_out(e)


@router.delete("/employees/{employee_id}")
def remove_employee(employee_id: str, _user: User, db: DB) -> dict:
    # Hidden, not deleted: payments already made to this person keep their history.
    _get_employee(db, employee_id).active = False
    return {"removed": employee_id}


class ImportIn(BaseModel):
    text: str = Field(max_length=200_000)


def _parse_row(cells: list[str]) -> EmployeeIn:
    cells = [c.strip() for c in cells] + [""] * 6
    name, channel_text, number, salary, bank_name, routing = cells[:6]
    channel = CHANNEL_ALIASES.get(channel_text.upper())
    if channel is None:
        raise ValueError(f"unknown method '{channel_text}' (use bKash, Nagad, Upay, Rocket or Bank)")
    try:
        salary_value = Decimal(salary.replace(",", "")) if salary else None
    except InvalidOperation as exc:
        raise ValueError(f"salary '{salary}' is not a number") from exc
    data = {"name": name, "channel": channel, "salary": salary_value}
    if channel == Channel.BANK:
        data |= {"bank_account": number, "bank_name": bank_name, "routing_number": routing}
    else:
        data["msisdn"] = number
    return EmployeeIn(**data)


@router.post("/employees/import", status_code=201)
def import_employees(body: ImportIn, _user: User, db: DB) -> dict:
    """Add many employees from pasted CSV lines, all or nothing.

    name, method, number or account, salary[, bank name, routing number]
    """
    parsed: list[EmployeeIn] = []
    errors: list[dict] = []
    for line_no, cells in enumerate(csv.reader(io.StringIO(body.text), skipinitialspace=True), start=1):
        if not cells or not "".join(cells).strip() or cells[0].strip().startswith("#"):
            continue
        if line_no == 1 and cells[0].strip().lower() == "name":
            continue  # header row
        try:
            parsed.append(_parse_row(cells))
        except ValidationError as exc:
            msg = "; ".join(e["msg"].removeprefix("Value error, ") for e in exc.errors())
            errors.append({"loc": [f"line {line_no}"], "msg": msg})
        except ValueError as exc:
            errors.append({"loc": [f"line {line_no}"], "msg": str(exc)})
    if errors or not parsed:
        message = "Nothing was imported. Fix these lines and try again." if errors else "No employees found."
        return JSONResponse(status_code=422, content=error_payload("IMPORT_INVALID", message, errors))
    for data in parsed:
        e = Employee()
        _apply(e, data)
        db.add(e)
    return {"imported": len(parsed)}


# --- bulk payments ---------------------------------------------------------------------------


class BatchItem(BaseModel):
    employee_id: str
    amount: Decimal = Field(gt=0, le=MAX_AMOUNT, max_digits=12, decimal_places=2)


class BatchIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=100)
    idempotency_key: str = Field(min_length=8, max_length=64)
    items: list[BatchItem] = Field(min_length=1, max_length=1000)


def _batch_summaries(db, batches: list[PayoutBatch]) -> list[dict]:
    ids = [b.id for b in batches]
    stats: dict[str, dict] = {b.id: {"counts": {s.value: 0 for s in PaymentStatus}, "paid": 0} for b in batches}
    if ids:
        rows = db.execute(
            select(Payment.batch_id, Payment.status, func.count(), func.sum(Payment.amount_minor))
            .where(Payment.batch_id.in_(ids))
            .group_by(Payment.batch_id, Payment.status)
        ).all()
        for batch_id, status, count, amount in rows:
            stats[batch_id]["counts"][status.value] = count
            if status == PaymentStatus.SUCCEEDED:
                stats[batch_id]["paid"] = amount or 0
    out = []
    for b in batches:
        counts = stats[b.id]["counts"]
        out.append(
            {
                "id": b.id,
                "title": b.title,
                "created_by": b.created_by,
                "created_at": b.created_at.isoformat(),
                "payment_count": b.payment_count,
                "total": money(b.total_minor),
                "paid_total": money(stats[b.id]["paid"]),
                "counts": counts,
                "done": counts["PENDING"] + counts["SUBMITTED"] == 0,
            }
        )
    return out


@router.post("/batches", status_code=202)
def create_batch(
    body: BatchIn,
    response: Response,
    user: User,
    db: DB,
    r: Annotated[redis.Redis, Depends(get_redis)],
) -> dict:
    existing = db.scalar(select(PayoutBatch).where(PayoutBatch.idempotency_key == body.idempotency_key))
    if existing is not None:
        response.status_code = 200
        response.headers["Idempotent-Replayed"] = "true"
        return _batch_summaries(db, [existing])[0]

    ids = [item.employee_id for item in body.items]
    if len(set(ids)) != len(ids):
        raise APIError(422, "DUPLICATE_EMPLOYEE", "An employee appears more than once in this payment.")
    employees = {e.id: e for e in db.scalars(select(Employee).where(Employee.id.in_(ids), Employee.active)).all()}
    if len(employees) != len(ids):
        raise APIError(422, "UNKNOWN_EMPLOYEE", "Some employees no longer exist. Reload and try again.")

    batch = PayoutBatch(
        id=str(uuid.uuid4()), idempotency_key=body.idempotency_key, title=body.title, created_by=user
    )
    payments = []
    for item in body.items:
        e = employees[item.employee_id]
        amount_minor = to_minor_units(item.amount)
        payments.append(
            Payment(
                idempotency_key=f"bulk-{uuid.uuid4().hex}",
                request_hash=idempotency.request_fingerprint(e.msisdn or e.bank_account, amount_minor, "BDT"),
                msisdn=e.msisdn,
                amount_minor=amount_minor,
                currency="BDT",
                channel=e.channel,
                payee_name=e.name,
                bank_name=e.bank_name,
                bank_account=e.bank_account,
                routing_number=e.routing_number,
                batch_id=batch.id,
                employee_id=e.id,
            )
        )
    batch.payment_count = len(payments)
    batch.total_minor = sum(p.amount_minor for p in payments)
    db.add(batch)
    db.flush()  # the batch row must exist before payments reference it
    db.add_all(payments)
    try:
        db.commit()  # the whole batch is saved, or none of it; then the workers can see the rows
    except IntegrityError:
        db.rollback()  # a concurrent request with the same key won the race
        existing = db.scalar(select(PayoutBatch).where(PayoutBatch.idempotency_key == body.idempotency_key))
        if existing is None:
            raise
        response.status_code = 200
        return _batch_summaries(db, [existing])[0]

    for p in payments:
        cache_status(r, p.id, p.status)
        try:
            submit_payment.delay(p.id)
        except Exception:
            # Stored as PENDING; the sweeper will queue it.
            ENQUEUE_FAILURES.labels(task="submit_payment").inc()
            logger.exception("could not enqueue batch payment; sweeper will retry", extra={"payment_id": p.id})
    logger.info("bulk payment created: %d payments", len(payments))
    return _batch_summaries(db, [batch])[0]


@router.get("/batches")
def list_batches(_user: User, db: DB, limit: int = 50) -> list[dict]:
    limit = max(1, min(limit, 200))
    batches = db.scalars(select(PayoutBatch).order_by(PayoutBatch.created_at.desc()).limit(limit)).all()
    return _batch_summaries(db, list(batches))


@router.get("/batches/{batch_id}")
def batch_detail(batch_id: str, _user: User, db: DB) -> dict:
    batch = db.get(PayoutBatch, batch_id)
    if batch is None:
        raise APIError(404, "BATCH_NOT_FOUND", "No bulk payment with this id.")
    payments = db.scalars(
        select(Payment).where(Payment.batch_id == batch_id).order_by(func.lower(Payment.payee_name))
    ).all()
    return {
        **_batch_summaries(db, [batch])[0],
        "payments": [payment_view(p) | {"employee_id": p.employee_id} for p in payments],
    }
