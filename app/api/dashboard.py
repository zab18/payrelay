"""Operator dashboard: one page to log in, send payments and watch the whole system work.

Served by the API process itself, so there is no extra server to run. These routes are
hidden from the OpenAPI contract: they are for people, not for API clients.
"""

import hmac
import logging
import time
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from prometheus_client import REGISTRY
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.api.v1 import to_out
from app.celery_app import CALLBACK_QUEUE, SUBMIT_QUEUE, celery_app
from app.config import get_settings
from app.db import get_db, get_engine
from app.errors import APIError
from app.models import CallbackEvent, Payment, PaymentStatus
from app.redis_client import get_redis
from app.security import sign

logger = logging.getLogger(__name__)

UI_DIR = Path(__file__).resolve().parent.parent / "ui"
COOKIE = "payrelay_session"
NO_STORE = {"Cache-Control": "no-store"}

router = APIRouter(include_in_schema=False)


# --- sessions: a signed, expiring cookie (no server-side state) ------------------------------


def _session_key() -> str:
    return "dashboard-session:" + get_settings().callback_secret.get_secret_value()


def make_session(username: str) -> str:
    expires = int(time.time()) + get_settings().dashboard_session_hours * 3600
    payload = f"{username}|{expires}"
    return f"{payload}|{sign(payload.encode(), _session_key())}"


def read_session(token: str | None) -> str | None:
    if not token or token.count("|") != 2:
        return None
    username, expires, sig = token.split("|")
    if not hmac.compare_digest(sign(f"{username}|{expires}".encode(), _session_key()), sig):
        return None
    if not expires.isdigit() or int(expires) < time.time():
        return None
    return username


def current_user(request: Request) -> str:
    user = read_session(request.cookies.get(COOKIE))
    if user is None:
        raise APIError(401, "NOT_LOGGED_IN", "Log in to use the dashboard.")
    return user


User = Annotated[str, Depends(current_user)]
DB = Annotated[Session, Depends(get_db)]


class LoginBody(BaseModel):
    username: str
    password: str


# --- pages -----------------------------------------------------------------------------------


@router.get("/")
def root(request: Request) -> RedirectResponse:
    logged_in = read_session(request.cookies.get(COOKIE)) is not None
    return RedirectResponse("/dashboard" if logged_in else "/login", status_code=303)


@router.get("/login")
def login_page(request: Request) -> Response:
    if read_session(request.cookies.get(COOKIE)) is not None:
        return RedirectResponse("/dashboard", status_code=303)
    return FileResponse(UI_DIR / "login.html", headers=NO_STORE)


@router.get("/dashboard")
def dashboard_page(request: Request) -> Response:
    if read_session(request.cookies.get(COOKIE)) is None:
        return RedirectResponse("/login", status_code=303)
    return FileResponse(UI_DIR / "dashboard.html", headers=NO_STORE)


# --- auth ------------------------------------------------------------------------------------


@router.post("/ui/login")
def login(body: LoginBody, response: Response) -> dict:
    s = get_settings()
    user_ok = hmac.compare_digest(body.username.encode(), s.dashboard_username.encode())
    pass_ok = hmac.compare_digest(body.password.encode(), s.dashboard_password.get_secret_value().encode())
    if not (user_ok and pass_ok):
        logger.warning("dashboard login failed")
        raise APIError(401, "INVALID_CREDENTIALS", "Wrong username or password.")
    response.set_cookie(
        COOKIE,
        make_session(s.dashboard_username),
        max_age=s.dashboard_session_hours * 3600,
        httponly=True,
        samesite="lax",
    )
    return {"username": s.dashboard_username}


@router.post("/ui/logout")
def logout(response: Response) -> dict:
    response.delete_cookie(COOKIE)
    return {"ok": True}


@router.get("/ui/api/me")
def me(user: User) -> dict:
    return {"username": user}


# --- system overview -------------------------------------------------------------------------


def _db_ok() -> bool:
    try:
        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


def _redis_ok() -> bool:
    try:
        return bool(get_redis().ping())
    except Exception:
        return False


def _broker_status() -> dict | None:
    """Message count and consumer (worker) count per queue, or None if RabbitMQ is unreachable."""
    try:
        with celery_app.connection_for_read() as conn:
            conn.ensure_connection(max_retries=1, timeout=3)
            channel = conn.default_channel
            queues = {}
            for name in (SUBMIT_QUEUE, CALLBACK_QUEUE):
                ok = channel.queue_declare(queue=name, passive=True)
                queues[name] = {"messages": ok.message_count, "consumers": ok.consumer_count}
            return queues
    except Exception:
        return None


def _provider_ok() -> bool:
    try:
        return httpx.get(f"{get_settings().provider_base_url}/health", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


def _worker(queues: dict | None, queue: str, role: str) -> dict:
    if queues is None:
        return {"ok": False, "detail": f"{role} · broker unreachable"}
    q = queues[queue]
    return {
        "ok": q["consumers"] > 0,
        "detail": f"{role} · {q['consumers']} worker(s) listening, {q['messages']} job(s) waiting",
    }


@router.get("/ui/api/overview")
def overview(_user: User, db: DB) -> dict:
    counts = dict(db.execute(select(Payment.status, func.count()).group_by(Payment.status)).all())
    by_status = {s.value: counts.get(s, 0) for s in PaymentStatus}
    queues = _broker_status()

    components = [
        {"name": "API server", "ok": True, "detail": "Accepts payments, receives provider callbacks"},
        {"name": "PostgreSQL", "ok": _db_ok(), "detail": "Source of truth for every payment"},
        {"name": "Redis", "ok": _redis_ok(), "detail": "Idempotency locks and status cache"},
        {
            "name": "RabbitMQ",
            "ok": queues is not None,
            "detail": "Job queue between the API and the workers",
        },
        {"name": "worker-submit", **_worker(queues, SUBMIT_QUEUE, "Sends payments to the provider")},
        {"name": "worker-callbacks", **_worker(queues, CALLBACK_QUEUE, "Applies the provider's results")},
        {"name": "Mock MFS provider", "ok": _provider_ok(), "detail": "Fake bKash/Nagad; fails on purpose"},
    ]
    return {
        "components": components,
        "payments": {"total": sum(by_status.values()), **by_status},
        "callbacks_recorded": db.scalar(select(func.count()).select_from(CallbackEvent)) or 0,
        "duplicates_blocked": int(REGISTRY.get_sample_value("payrelay_idempotent_replays_total") or 0),
    }


# --- payments --------------------------------------------------------------------------------


def payment_view(p: Payment) -> dict:
    """The public payment shape plus who it was for and how it was sent (destination stays masked)."""
    view = to_out(p).model_dump(mode="json")
    view.update(
        destination=view["msisdn"],
        channel=p.channel or "BKASH",
        payee_name=p.payee_name,
        bank_name=p.bank_name,
        batch_id=p.batch_id,
    )
    return view


@router.get("/ui/api/payments")
def list_payments(_user: User, db: DB, limit: int = 50) -> list[dict]:
    limit = max(1, min(limit, 200))
    rows = db.scalars(select(Payment).order_by(Payment.created_at.desc()).limit(limit)).all()
    return [payment_view(p) for p in rows]


@router.get("/ui/api/payments/{payment_id}")
def payment_detail(payment_id: str, _user: User, db: DB) -> dict:
    payment = db.get(Payment, payment_id)
    if payment is None:
        raise APIError(404, "PAYMENT_NOT_FOUND", "No payment with this id.")
    events = db.scalars(
        select(CallbackEvent).where(CallbackEvent.payment_id == payment_id).order_by(CallbackEvent.received_at)
    ).all()
    return {
        "payment": payment_view(payment),
        "callbacks": [
            {"event_id": e.event_id, "status": e.status, "received_at": e.received_at.isoformat()} for e in events
        ],
    }
