"""HTTP client for the MFS provider (bKash/Nagad-style disbursement API, simulated here)."""

from functools import lru_cache

import httpx

from app.config import get_settings


class ProviderTemporaryError(Exception):
    """Timeout, connection error, 5xx or 429. Retrying later may succeed."""


class ProviderRejectedError(Exception):
    """4xx. The provider looked at the request and said no; retrying will not help."""


class ProviderClient:
    def __init__(self, base_url: str, timeout: float, http: httpx.Client | None = None):
        self._http = http or httpx.Client(base_url=base_url, timeout=timeout)

    def submit_disbursement(
        self,
        *,
        payment_id: str,
        msisdn: str | None,
        amount_minor: int,
        currency: str,
        callback_url: str,
        channel: str = "BKASH",
        bank: dict | None = None,
    ) -> str:
        """Ask the provider to pay out. Returns the provider's reference.

        Our payment id goes in the provider's Idempotency-Key header. That matters because a
        timeout is ambiguous: the provider may have processed the request before we gave up.
        When we retry, the provider sees the same key and returns the original result instead
        of paying twice.
        """
        try:
            resp = self._http.post(
                "/api/disbursements",
                json={
                    "payment_id": payment_id,
                    "channel": channel,
                    "msisdn": msisdn,
                    "bank": bank,
                    "amount_minor": amount_minor,
                    "currency": currency,
                    "callback_url": callback_url,
                },
                headers={"Idempotency-Key": payment_id},
            )
        except httpx.TimeoutException as exc:
            raise ProviderTemporaryError("provider timed out") from exc
        except httpx.TransportError as exc:
            raise ProviderTemporaryError(f"provider unreachable ({exc.__class__.__name__})") from exc

        if resp.status_code == 429 or resp.status_code >= 500:
            raise ProviderTemporaryError(f"provider returned {resp.status_code}")
        if resp.status_code >= 400:
            raise ProviderRejectedError(f"provider rejected the request ({resp.status_code}): {resp.text[:200]}")
        return resp.json()["provider_ref"]


@lru_cache
def get_provider_client() -> ProviderClient:
    settings = get_settings()
    return ProviderClient(settings.provider_base_url, settings.provider_timeout_seconds)
