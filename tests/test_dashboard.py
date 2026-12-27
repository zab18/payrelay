import pytest

from app.api import dashboard
from tests.conftest import create


@pytest.fixture(autouse=True)
def _no_external_checks(monkeypatch):
    queues = {
        "payments.submit": {"messages": 0, "consumers": 1},
        "payments.callbacks": {"messages": 2, "consumers": 0},
    }
    monkeypatch.setattr(dashboard, "_broker_status", lambda: queues)
    monkeypatch.setattr(dashboard, "_provider_ok", lambda: True)


def login(client, password="payrelay"):
    return client.post("/ui/login", json={"username": "admin", "password": password})


def test_pages_redirect_to_login_until_signed_in(client):
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/dashboard", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/login").status_code == 200

    assert login(client).status_code == 200
    assert client.get("/", follow_redirects=False).headers["location"] == "/dashboard"
    assert client.get("/dashboard").status_code == 200


def test_wrong_password_is_rejected(client):
    resp = login(client, password="nope")
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "INVALID_CREDENTIALS"
    assert client.get("/ui/api/payments").status_code == 401


def test_tampered_session_cookie_is_rejected(client):
    login(client)
    token = client.cookies.get(dashboard.COOKIE)
    user, expires, sig = token.split("|")
    client.cookies.set(dashboard.COOKIE, f"{user}|{int(expires) + 999999}|{sig}")
    assert client.get("/ui/api/payments").status_code == 401


def test_logout_ends_the_session(client):
    login(client)
    client.post("/ui/logout")
    assert client.get("/ui/api/payments").status_code == 401


def test_lists_payments_masked_with_detail(client):
    payment_id = create(client).json()["id"]
    login(client)

    rows = client.get("/ui/api/payments").json()
    assert [r["id"] for r in rows] == [payment_id]
    assert rows[0]["msisdn"] == "017****5678"

    detail = client.get(f"/ui/api/payments/{payment_id}").json()
    assert detail["payment"]["status"] == "SUBMITTED"
    assert detail["callbacks"] == []
    assert client.get("/ui/api/payments/nope").status_code == 404


def test_overview_reports_components_and_totals(client):
    create(client)
    create(client)  # replay with the same key
    login(client)

    o = client.get("/ui/api/overview").json()
    assert o["payments"]["total"] == 1
    assert o["duplicates_blocked"] >= 1
    status = {c["name"]: c["ok"] for c in o["components"]}
    assert status["PostgreSQL"] and status["Redis"] and status["RabbitMQ"] and status["worker-submit"]
    assert status["worker-callbacks"] is False  # no consumers on that queue in this fake


def test_dashboard_is_not_part_of_the_api_contract(client):
    paths = client.get("/openapi.json").json()["paths"]
    assert not any(p.startswith(("/ui", "/dashboard", "/login")) for p in paths)
