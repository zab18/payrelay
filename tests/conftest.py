import hashlib
import hmac
import json

import fakeredis
import pytest
from fastapi.testclient import TestClient

from app import db as db_module
from app import provider as provider_module
from app import tasks as tasks_module
from app.celery_app import celery_app
from app.config import get_settings
from app.main import create_app
from app.provider import ProviderRejectedError, ProviderTemporaryError
from app.redis_client import set_redis


class FakeProvider:
    """Stands in for the MFS provider. Script failures with `fail_times` / `reject`."""

    def __init__(self):
        self.calls: list[dict] = []
        self.fail_times = 0
        self.always_fail = False
        self.reject = False
        self._refs: dict[str, str] = {}

    def submit_disbursement(self, **kwargs) -> str:
        self.calls.append(kwargs)
        if self.reject:
            raise ProviderRejectedError("provider rejected the request (400): invalid wallet 01712345678")
        if self.always_fail or self.fail_times > 0:
            self.fail_times -= 1
            raise ProviderTemporaryError("provider returned 503")
        return self._refs.setdefault(kwargs["payment_id"], f"MFS{len(self._refs) + 1:06d}")


@pytest.fixture(autouse=True)
def _environment(tmp_path, monkeypatch):
    db_module.init_engine(f"sqlite:///{tmp_path / 'test.db'}")
    db_module.create_tables()

    set_redis(fakeredis.FakeRedis(decode_responses=True))

    # Run tasks inline. Errors are NOT propagated into the API call (just like production,
    # where the worker is a separate process); this also lets eager retries loop.
    # Tests that need a task's outcome call `.get()`, which re-raises task errors.
    celery_app.conf.task_always_eager = True
    celery_app.conf.task_eager_propagates = False

    # No real waiting between retries in tests.
    monkeypatch.setattr(tasks_module, "backoff_seconds", lambda *a, **k: 0)
    yield
    set_redis(None)


@pytest.fixture
def provider(monkeypatch) -> FakeProvider:
    fake = FakeProvider()
    monkeypatch.setattr(tasks_module, "get_provider_client", lambda: fake)
    monkeypatch.setattr(provider_module, "get_provider_client", lambda: fake)
    return fake


@pytest.fixture
def client(provider) -> TestClient:
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def signed():
    """Build (body, headers) for a correctly signed provider callback."""

    def _signed(payload: dict, secret: str | None = None):
        raw = json.dumps(payload).encode()
        secret = secret or get_settings().callback_secret.get_secret_value()
        sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return raw, {"content-type": "application/json", "X-Signature": sig}

    return _signed


def create(client: TestClient, key: str = "key-00000001", msisdn: str = "01712345678", amount: str = "150.50"):
    return client.post("/v1/payments", json={"msisdn": msisdn, "amount": amount}, headers={"Idempotency-Key": key})
