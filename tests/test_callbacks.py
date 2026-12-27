from tests.conftest import create


def _callback(payment_id: str, event_id: str = "evt-1", status: str = "SUCCEEDED", reason=None) -> dict:
    return {
        "event_id": event_id,
        "payment_id": payment_id,
        "provider_ref": "MFS000001",
        "status": status,
        "reason": reason,
    }


def test_valid_callback_marks_payment_succeeded(client, signed):
    payment_id = create(client).json()["id"]
    raw, headers = signed(_callback(payment_id))

    resp = client.post("/v1/callbacks/provider", content=raw, headers=headers)
    assert resp.status_code == 202
    assert client.get(f"/v1/payments/{payment_id}").json()["status"] == "SUCCEEDED"
    assert client.get(f"/v1/payments/{payment_id}/status").json()["status"] == "SUCCEEDED"


def test_bad_signature_is_rejected(client, signed):
    payment_id = create(client).json()["id"]
    raw, headers = signed(_callback(payment_id), secret="wrong-secret")

    resp = client.post("/v1/callbacks/provider", content=raw, headers=headers)
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "INVALID_SIGNATURE"
    assert client.get(f"/v1/payments/{payment_id}").json()["status"] == "SUBMITTED"


def test_missing_signature_is_rejected(client):
    resp = client.post("/v1/callbacks/provider", json=_callback("x"))
    assert resp.status_code == 401


def test_malformed_callback_is_422(client, signed):
    raw, headers = signed({"event_id": "evt-1", "status": "MAYBE"})
    resp = client.post("/v1/callbacks/provider", content=raw, headers=headers)
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "INVALID_CALLBACK"


def test_duplicate_delivery_is_a_no_op(client, signed):
    from app.tasks import process_callback

    payment_id = create(client).json()["id"]
    event = _callback(payment_id, event_id="evt-dup")

    assert process_callback.delay(event).get() == "applied"
    assert process_callback.delay(event).get() == "duplicate"


def test_final_status_is_never_overwritten(client):
    from app.tasks import process_callback

    payment_id = create(client).json()["id"]
    process_callback.delay(_callback(payment_id, event_id="evt-a", status="FAILED", reason="declined")).get()
    result = process_callback.delay(_callback(payment_id, event_id="evt-b", status="SUCCEEDED")).get()

    assert result == "already_final"
    assert client.get(f"/v1/payments/{payment_id}").json()["status"] == "FAILED"


def test_callback_arriving_before_submit_finishes(client, provider):
    """Race: the provider's callback lands before our worker records SUBMITTED."""
    from app.api import v1
    from app.tasks import _mark_submitted, process_callback

    original = v1.submit_payment.delay
    v1.submit_payment.delay = lambda *_: None  # hold the submit task back
    try:
        payment_id = create(client, key="race-key-01").json()["id"]
    finally:
        v1.submit_payment.delay = original

    assert process_callback.delay(_callback(payment_id, event_id="evt-early")).get() == "applied"
    _mark_submitted(payment_id, "MFS000001")  # the late worker must not undo SUCCEEDED

    assert client.get(f"/v1/payments/{payment_id}").json()["status"] == "SUCCEEDED"


def test_callback_for_unknown_payment_is_ignored():
    from app.tasks import process_callback

    assert process_callback.delay(_callback("no-such-payment")).get() == "unknown_payment"
