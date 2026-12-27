from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.models import PaymentStatus

BD_MSISDN_PATTERN = r"^01[3-9]\d{8}$"


class PaymentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    msisdn: str = Field(
        pattern=BD_MSISDN_PATTERN, description="Bangladeshi mobile wallet number", examples=["01712345678"]
    )
    amount: Decimal = Field(gt=0, le=Decimal("500000"), max_digits=12, decimal_places=2, examples=["150.50"])
    currency: Literal["BDT"] = "BDT"


class PaymentOut(BaseModel):
    id: str
    status: PaymentStatus
    msisdn: str = Field(description="Masked wallet number, e.g. 017****5678")
    amount: str = Field(examples=["150.50"])
    currency: str
    provider_ref: str | None
    failure_reason: str | None
    created_at: datetime
    updated_at: datetime


class PaymentStatusOut(BaseModel):
    id: str
    status: PaymentStatus


class ProviderCallback(BaseModel):
    """What the MFS provider POSTs to us once a disbursement settles."""

    event_id: str = Field(min_length=1, max_length=64)
    payment_id: str = Field(min_length=1, max_length=36)
    provider_ref: str = Field(min_length=1, max_length=64)
    status: Literal["SUCCEEDED", "FAILED"]
    reason: str | None = Field(default=None, max_length=255)


class Accepted(BaseModel):
    accepted: bool = True


class ErrorBody(BaseModel):
    code: str = Field(examples=["PAYMENT_NOT_FOUND"])
    message: str
    request_id: str | None = Field(default=None, description="Quote this to support; matches X-Request-ID")
    details: list[dict[str, Any]] | None = None


class ErrorResponse(BaseModel):
    error: ErrorBody
