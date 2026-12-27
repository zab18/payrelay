import json
import logging
import re
import uuid

from app.context import correlation_id
from app.errors import error_payload

logger = logging.getLogger(__name__)

_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9\-_.]{8,64}$")


class CorrelationIdMiddleware:
    """Pure ASGI middleware.

    - Reuses the caller's X-Request-ID (if it looks sane) or generates one.
    - Puts it in a context variable so every log line and Celery task can carry it.
    - Echoes it back in the response header.
    - Turns any unhandled exception into a clean JSON 500 that still has the request id,
      so a stack trace never leaks to the client.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = dict(scope["headers"]).get(b"x-request-id", b"").decode("latin-1")
        request_id = incoming if _VALID_REQUEST_ID.match(incoming) else uuid.uuid4().hex
        token = correlation_id.set(request_id)
        started = False

        async def send_with_id(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                message["headers"] = [*message.get("headers", []), (b"x-request-id", request_id.encode())]
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            logger.exception("unhandled error")
            if started:
                raise
            body = json.dumps(
                error_payload("INTERNAL_ERROR", "Unexpected error. Quote the request_id when contacting support.")
            ).encode()
            await send_with_id(
                {
                    "type": "http.response.start",
                    "status": 500,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
                }
            )
            await send({"type": "http.response.body", "body": body})
        finally:
            correlation_id.reset(token)
