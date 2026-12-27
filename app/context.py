from contextvars import ContextVar

# One ID per request, carried into logs and into every Celery task the request starts,
# so a single payment can be traced across the API, the broker and the workers.
correlation_id: ContextVar[str | None] = ContextVar("correlation_id", default=None)
