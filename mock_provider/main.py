"""A fake MFS provider, so the whole flow runs locally.

It behaves like the real thing in the ways that matter for testing reliability:
  * fails some requests with 503 (MOCK_FAILURE_RATE), so you can watch Celery retry
  * honours Idempotency-Key, so a retried request never pays twice
  * reports the final result later via an HMAC-signed callback
  * declines some payments (MOCK_DECLINE_RATE)
  * sometimes delivers the same callback twice (MOCK_DUPLICATE_RATE), like real providers do
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import uuid
from typing import Annotated

import httpx
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException
from pydantic import BaseModel

FAILURE_RATE = float(os.getenv("MOCK_FAILURE_RATE", "0.3"))
DECLINE_RATE = float(os.getenv("MOCK_DECLINE_RATE", "0.1"))
DUPLICATE_RATE = float(os.getenv("MOCK_DUPLICATE_RATE", "0.2"))
SECRET = os.getenv("PAYRELAY_CALLBACK_SECRET", "dev-only-secret")

logger = logging.getLogger("mock_provider")
app = FastAPI(title="Mock MFS provider")
_processed: dict[str, str] = {}  # Idempotency-Key -> provider_ref


class BankDetails(BaseModel):
    bank_name: str
    account_number: str
    routing_number: str
    account_name: str | None = None


class Disbursement(BaseModel):
    payment_id: str
    channel: str = "BKASH"
    msisdn: str | None = None
    bank: BankDetails | None = None
    amount_minor: int
    currency: str
    callback_url: str


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/api/disbursements", status_code=202)
async def disburse(
    body: Disbursement,
    background: BackgroundTasks,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
) -> dict:
    if idempotency_key in _processed:
        return {"provider_ref": _processed[idempotency_key], "replayed": True}
    # A request without a destination is the caller's bug: reject it (4xx, not worth retrying).
    if (body.channel == "BANK" and body.bank is None) or (body.channel != "BANK" and not body.msisdn):
        raise HTTPException(status_code=400, detail=f"missing destination for channel {body.channel}")
    if random.random() < FAILURE_RATE:
        raise HTTPException(status_code=503, detail="temporarily unavailable")

    provider_ref = "MFS" + uuid.uuid4().hex[:12].upper()
    _processed[idempotency_key] = provider_ref
    background.add_task(_send_callback, body, provider_ref)
    return {"provider_ref": provider_ref}


async def _send_callback(body: Disbursement, provider_ref: str) -> None:
    await asyncio.sleep(random.uniform(1, 3))
    declined = random.random() < DECLINE_RATE
    raw = json.dumps(
        {
            "event_id": uuid.uuid4().hex,
            "payment_id": body.payment_id,
            "provider_ref": provider_ref,
            "status": "FAILED" if declined else "SUCCEEDED",
            "reason": "Receiver wallet limit exceeded" if declined else None,
        }
    ).encode()
    signature = hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
    deliveries = 2 if random.random() < DUPLICATE_RATE else 1

    async with httpx.AsyncClient(timeout=5) as client:
        for _ in range(deliveries):
            for attempt in range(5):
                try:
                    resp = await client.post(
                        body.callback_url,
                        content=raw,
                        headers={"content-type": "application/json", "X-Signature": signature},
                    )
                    if resp.status_code < 500:
                        break
                except httpx.HTTPError:
                    logger.warning("callback delivery failed; will retry")
                await asyncio.sleep(2**attempt)
