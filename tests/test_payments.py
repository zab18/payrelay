from tests.conftest import create


def test_create_payment_is_accepted_then_submitted(client, provider):
    resp = create(client)
    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "PENDING"
    assert body["amount"] == "150.50"
    assert body["msisdn"] == "017****5678"  # never returned in full

    # Eager Celery already ran the worker; the payment is now with the provider.
    payment = client.get(f"/v1/payments/{body['id']}").json()
    assert payment["status"] == "SUBMITTED"
    assert payment["provider_ref"] == "MFS000001"
    assert provider.calls[0]["amount_minor"] == 15050  # paisa, not a float


def test_same_idempotency_key_returns_original_payment(client, provider):
    first = create(client, key="retry-key-1")
    second = create(client, key="retry-key-1")

    assert second.status_code == 200
    assert second.headers["Idempotent-Replayed"] == "true"
    assert second.json()["id"] == first.json()["id"]
    assert len(provider.calls) == 1  # paid once, not twice


def test_idempotency_survives_redis_being_flushed(client, provider):
    from app.redis_client import get_redis

    first = create(client, key="flush-key-1")
    get_redis().flushall()
    second = create(client, key="flush-key-1")

    assert second.status_code == 200
    assert second.json()["id"] == first.json()["id"]
    assert len(provider.calls) == 1


def test_reusing_key_with_different_body_is_rejected(client):
    create(client, key="reuse-key-1", amount="100.00")
    resp = create(client, key="reuse-key-1", amount="999.00")
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"


def test_same_amount_written_differently_is_the_same_request(client):
    create(client, key="norm-key-1", amount="100.5")
    resp = create(client, key="norm-key-1", amount="100.50")
    assert resp.status_code == 200


def test_key_in_progress_returns_409(client):
    from app.redis_client import get_redis

    get_redis().set("payrelay:idem:busy-key-1", "IN_PROGRESS")
    resp = create(client, key="busy-key-1")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "REQUEST_IN_PROGRESS"


def test_missing_idempotency_key_is_a_validation_error(client):
    resp = client.post("/v1/payments", json={"msisdn": "01712345678", "amount": "10"})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"


def test_invalid_msisdn_is_rejected_without_echoing_it(client):
    resp = create(client, msisdn="0123")
    assert resp.status_code == 422
    assert "0123" not in resp.text


def test_unknown_payment_is_404_with_request_id(client):
    resp = client.get("/v1/payments/does-not-exist", headers={"X-Request-ID": "trace-abc-123"})
    assert resp.status_code == 404
    assert resp.json()["error"] == {
        "code": "PAYMENT_NOT_FOUND",
        "message": "No payment with this id.",
        "request_id": "trace-abc-123",
    }
    assert resp.headers["X-Request-ID"] == "trace-abc-123"


def test_status_poll_is_served_from_redis(client):
    payment_id = create(client).json()["id"]
    resp = client.get(f"/v1/payments/{payment_id}/status")
    assert resp.json()["status"] == "SUBMITTED"
    assert resp.headers["X-Cache"] == "HIT"


def test_status_poll_falls_back_to_database(client):
    from app.redis_client import get_redis

    payment_id = create(client).json()["id"]
    get_redis().flushall()
    resp = client.get(f"/v1/payments/{payment_id}/status")
    assert resp.headers["X-Cache"] == "MISS"
    assert resp.json()["status"] == "SUBMITTED"


def test_payment_is_kept_when_broker_is_down(client, monkeypatch):
    from app.api import v1

    def broker_down(*_args, **_kwargs):
        raise ConnectionError("broker unreachable")

    monkeypatch.setattr(v1.submit_payment, "delay", broker_down)
    resp = create(client, key="broker-down-1")
    assert resp.status_code == 202  # accepted; the sweeper will queue it later
    assert client.get(f"/v1/payments/{resp.json()['id']}").json()["status"] == "PENDING"


def test_unexpected_error_returns_clean_500(client, monkeypatch):
    from app.api import v1

    def boom(*_args, **_kwargs):
        raise RuntimeError("database exploded: 01712345678")

    monkeypatch.setattr(v1, "to_out", boom)
    resp = create(client, key="boom-key-01")
    assert resp.status_code == 500
    assert resp.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "exploded" not in resp.text
    assert resp.json()["error"]["request_id"] == resp.headers["X-Request-ID"]
