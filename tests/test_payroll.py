import pytest

from app.db import session_scope
from app.models import Payment


@pytest.fixture
def admin(client):
    assert client.post("/ui/login", json={"username": "admin", "password": "payrelay"}).status_code == 200
    return client


def add(client, **fields):
    body = {"name": "Rahim", "channel": "BKASH", "msisdn": "01712345678", "salary": "25000"} | fields
    return client.post("/ui/api/employees", json=body)


BANK = {
    "name": "Karim",
    "channel": "BANK",
    "bank_name": "Dutch-Bangla Bank",
    "bank_account": "1234567890123",
    "routing_number": "090261234",
    "salary": "40000.50",
}


def test_employee_endpoints_need_login(client):
    assert client.get("/ui/api/employees").status_code == 401
    assert client.post("/ui/api/batches", json={}).status_code == 401


def test_add_edit_and_remove_employees(admin):
    wallet = add(admin).json()
    bank = add(admin, **BANK).json()
    assert wallet["destination"] == "01712345678" and wallet["salary"] == "25000.00"
    assert bank["destination"] == "Dutch-Bangla Bank · 1234567890123" and bank["msisdn"] is None

    edited = admin.put(f"/ui/api/employees/{wallet['id']}", json={
        "name": "Rahim Uddin", "channel": "NAGAD", "msisdn": "01812345678", "salary": "26000"
    }).json()
    assert (edited["name"], edited["channel"], edited["salary"]) == ("Rahim Uddin", "NAGAD", "26000.00")

    admin.delete(f"/ui/api/employees/{bank['id']}")
    assert [e["name"] for e in admin.get("/ui/api/employees").json()] == ["Rahim Uddin"]


@pytest.mark.parametrize(
    "fields",
    [
        {"msisdn": "0123"},  # not a mobile number
        {"channel": "BANK", "msisdn": None},  # bank details missing
        {**BANK, "routing_number": "12"},
        {"salary": "-5"},
    ],
)
def test_invalid_employee_is_rejected(admin, fields):
    resp = add(admin, **fields)
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"


def test_import_is_all_or_nothing(admin):
    bad = "name,method,number,salary\nAsha, bKash, 01712345678, 20000\nBilal, Nagad, 999, 15000\n"
    resp = admin.post("/ui/api/employees/import", json={"text": bad})
    assert resp.status_code == 422
    assert resp.json()["error"]["details"][0]["loc"] == ["line 3"]
    assert admin.get("/ui/api/employees").json() == []

    good = (
        "Asha, bKash, 01712345678, 20000\n"
        "Bilal, Nagad, 01812345678, \"15,000\"\n"
        "Chandra, Bank, 1234567890123, 30000, BRAC Bank, 060261234\n"
    )
    assert admin.post("/ui/api/employees/import", json={"text": good}).json() == {"imported": 3}
    employees = {e["name"]: e for e in admin.get("/ui/api/employees").json()}
    assert employees["Bilal"]["salary"] == "15000.00"
    assert employees["Chandra"]["channel"] == "BANK"


def test_bulk_payment_pays_everyone_once(admin, provider):
    a = add(admin).json()
    b = add(admin, **BANK).json()
    body = {
        "title": "December salary",
        "idempotency_key": "batch-0000001",
        "items": [{"employee_id": a["id"], "amount": "25000"}, {"employee_id": b["id"], "amount": "40000.50"}],
    }
    resp = admin.post("/ui/api/batches", json=body)
    assert resp.status_code == 202
    batch = resp.json()
    assert batch["payment_count"] == 2 and batch["total"] == "65000.50"

    # Clicking "send" again with the same key returns the same batch: nobody is paid twice.
    again = admin.post("/ui/api/batches", json=body)
    assert again.status_code == 200 and again.json()["id"] == batch["id"]
    assert len(provider.calls) == 2

    bank_call = next(c for c in provider.calls if c["channel"] == "BANK")
    assert bank_call["msisdn"] is None
    assert bank_call["bank"] == {
        "bank_name": "Dutch-Bangla Bank",
        "account_number": "1234567890123",
        "routing_number": "090261234",
        "account_name": "Karim",
    }

    detail = admin.get(f"/ui/api/batches/{batch['id']}").json()
    assert detail["counts"]["SUBMITTED"] == 2
    by_name = {p["payee_name"]: p for p in detail["payments"]}
    assert by_name["Karim"]["destination"] == "*********0123"  # account masked
    assert by_name["Rahim"]["destination"] == "017****5678"
    assert [x["title"] for x in admin.get("/ui/api/batches").json()] == ["December salary"]


def test_editing_an_employee_does_not_change_past_payments(admin, provider):
    a = add(admin).json()
    admin.post("/ui/api/batches", json={
        "title": "Bonus", "idempotency_key": "batch-0000002", "items": [{"employee_id": a["id"], "amount": "500"}]
    })
    admin.put(f"/ui/api/employees/{a['id']}", json={"name": "Rahim", "channel": "BKASH", "msisdn": "01999999999"})
    with session_scope() as db:
        assert db.query(Payment).one().msisdn == "01712345678"


def test_batch_rejects_unknown_or_repeated_employees(admin):
    a = add(admin).json()
    base = {"title": "X", "idempotency_key": "batch-0000003"}
    dup = admin.post("/ui/api/batches", json=base | {"items": [{"employee_id": a["id"], "amount": "1"}] * 2})
    assert dup.json()["error"]["code"] == "DUPLICATE_EMPLOYEE"
    unknown = admin.post("/ui/api/batches", json=base | {"items": [{"employee_id": "nope", "amount": "1"}]})
    assert unknown.json()["error"]["code"] == "UNKNOWN_EMPLOYEE"
    with session_scope() as db:
        assert db.query(Payment).count() == 0
