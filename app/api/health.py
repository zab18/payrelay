from fastapi import APIRouter, Response
from sqlalchemy import text

from app.db import get_engine
from app.redis_client import get_redis

router = APIRouter(prefix="/health", tags=["health"])


@router.get("/live", summary="Liveness: the process is up")
def live() -> dict:
    return {"status": "ok"}


@router.get("/ready", summary="Readiness: dependencies are reachable")
def ready(response: Response) -> dict:
    checks: dict[str, str] = {}
    try:
        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception:
        checks["database"] = "down"
    try:
        get_redis().ping()
        checks["redis"] = "ok"
    except Exception:
        checks["redis"] = "down"

    healthy = all(v == "ok" for v in checks.values())
    if not healthy:
        response.status_code = 503
    return {"status": "ok" if healthy else "degraded", "checks": checks}
