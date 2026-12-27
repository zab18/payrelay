"""Masking, logging, health checks and the API contract."""

import json
import logging
from pathlib import Path

from app.context import correlation_id
from app.logging_setup import JsonFormatter
from app.main import create_app
from app.masking import mask_msisdn, mask_text
from app.security import sign, verify_signature

OPENAPI_SNAPSHOT = Path(__file__).resolve().parent.parent / "openapi.json"


def test_mask_msisdn():
    assert mask_msisdn("01712345678") == "017****5678"
    assert mask_text("paid 01912345678 and 01812345678") == "paid 019****5678 and 018****5678"
    assert mask_text("order 123456789012345") == "order 123456789012345"  # not a wallet number


def test_log_lines_are_json_masked_and_correlated():
    token = correlation_id.set("req-123")
    try:
        record = logging.LogRecord("t", logging.INFO, __file__, 1, "sending to %s", ("01712345678",), None)
        record.payment_id = "p-1"
        line = json.loads(JsonFormatter().format(record))
    finally:
        correlation_id.reset(token)
    assert line["msg"] == "sending to 017****5678"
    assert line["correlation_id"] == "req-123"
    assert line["payment_id"] == "p-1"


def test_signature_check():
    assert verify_signature(b"{}", sign(b"{}", "s3cret"), "s3cret")
    assert not verify_signature(b"{}", sign(b"{}", "other"), "s3cret")
    assert not verify_signature(b"{}", None, "s3cret")


def test_health_endpoints(client):
    assert client.get("/health/live").json() == {"status": "ok"}
    ready = client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.json()["checks"] == {"database": "ok", "redis": "ok"}


def test_readiness_reports_redis_down(client):
    from app.redis_client import set_redis

    class DeadRedis:
        def ping(self):
            raise ConnectionError("down")

    set_redis(DeadRedis())
    resp = client.get("/health/ready")
    assert resp.status_code == 503
    assert resp.json()["checks"]["redis"] == "down"


def test_request_id_is_generated_when_missing(client):
    assert len(client.get("/health/live").headers["X-Request-ID"]) == 32


def test_unknown_route_uses_standard_error_shape(client):
    resp = client.get("/v2/nope")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "NOT_FOUND"
    assert resp.json()["error"]["request_id"] == resp.headers["X-Request-ID"]


def test_metrics_endpoint(client):
    resp = client.get("/metrics/")
    assert resp.status_code == 200
    assert "payrelay_payments_created_total" in resp.text


def test_api_contract_matches_snapshot():
    """Contract test: any change to the public API shows up as a diff in openapi.json.

    If the change is intended, regenerate with `python scripts/export_openapi.py`
    and commit the new file so reviewers see exactly what changed for clients.
    """
    current = create_app().openapi()
    snapshot = json.loads(OPENAPI_SNAPSHOT.read_text())
    assert current == snapshot, "API contract changed; run scripts/export_openapi.py and review the diff"
