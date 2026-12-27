import uuid

from celery import Celery, signals
from kombu import Queue

from app.config import get_settings
from app.context import correlation_id
from app.logging_setup import configure_logging

SUBMIT_QUEUE = "payments.submit"
CALLBACK_QUEUE = "payments.callbacks"

settings = get_settings()

celery_app = Celery("payrelay", broker=settings.broker_url, include=["app.tasks"])

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    # Reliability: a task is acknowledged only after it finishes. If a worker dies mid-task,
    # the broker hands the message to another worker. That means a task can run twice,
    # which is why every task in app/tasks.py is written to be safe to repeat.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    # Each worker process reserves one message at a time, so a slow provider call doesn't
    # leave other messages stuck behind it in a busy worker's prefetch buffer.
    worker_prefetch_multiplier=1,
    task_soft_time_limit=45,
    task_time_limit=60,
    # Queue isolation: outbound provider calls and inbound callbacks run on separate queues
    # with separate workers. A provider outage that backs up submissions can't delay
    # processing of callbacks that are already arriving.
    task_queues=(Queue(SUBMIT_QUEUE), Queue(CALLBACK_QUEUE)),
    task_default_queue=SUBMIT_QUEUE,
    task_routes={
        "payrelay.submit_payment": {"queue": SUBMIT_QUEUE},
        "payrelay.requeue_stuck_payments": {"queue": SUBMIT_QUEUE},
        "payrelay.process_callback": {"queue": CALLBACK_QUEUE},
    },
    beat_schedule={
        "requeue-stuck-payments": {"task": "payrelay.requeue_stuck_payments", "schedule": 60.0},
    },
    broker_connection_retry_on_startup=True,
    worker_hijack_root_logger=False,
)


@signals.setup_logging.connect
def _setup_logging(**_kwargs):
    configure_logging(settings.log_level)


# --- correlation ID propagation: API request -> broker message -> worker logs ---------------

_tokens: dict[str, list] = {}


# Note: Celery already uses the name "correlation_id" internally (it holds the task id),
# so our header gets its own name.
REQUEST_ID_HEADER = "x_request_id"


@signals.before_task_publish.connect
def _attach_correlation_id(headers=None, **_kwargs):
    cid = correlation_id.get()
    if cid and headers is not None:
        headers.setdefault(REQUEST_ID_HEADER, cid)


@signals.task_prerun.connect
def _bind_correlation_id(task_id=None, task=None, **_kwargs):
    cid = getattr(task.request, REQUEST_ID_HEADER, None) or correlation_id.get() or uuid.uuid4().hex
    _tokens.setdefault(task_id, []).append(correlation_id.set(cid))


@signals.task_postrun.connect
def _unbind_correlation_id(task_id=None, **_kwargs):
    stack = _tokens.get(task_id)
    if stack:
        correlation_id.reset(stack.pop())
        if not stack:
            _tokens.pop(task_id, None)
