from contextlib import asynccontextmanager

from fastapi import FastAPI
from prometheus_client import make_asgi_app

from app.api import dashboard, health, payroll, v1
from app.config import get_settings
from app.db import create_tables
from app.errors import register_error_handlers
from app.logging_setup import configure_logging
from app.middleware import CorrelationIdMiddleware

DESCRIPTION = """
Asynchronous mobile-wallet disbursement service.

* `POST /v1/payments` accepts a payment (idempotent) and hands it to a Celery worker.
* The worker calls the MFS provider with retries and exponential backoff.
* The provider reports the final result later on `POST /v1/callbacks/provider` (HMAC-signed).
* Every response carries `X-Request-ID`; every error has the same JSON shape.
"""


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_logging(get_settings().log_level)
    create_tables()
    yield


def create_app() -> FastAPI:
    app = FastAPI(title="PayRelay", version="1.0.0", description=DESCRIPTION, lifespan=lifespan)
    app.add_middleware(CorrelationIdMiddleware)
    register_error_handlers(app)
    app.include_router(health.router)
    app.include_router(v1.router)
    app.include_router(dashboard.router)
    app.include_router(payroll.router)
    app.mount("/metrics", make_asgi_app())
    return app


app = create_app()
