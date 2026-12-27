from prometheus_client import Counter

PAYMENTS_CREATED = Counter("payrelay_payments_created_total", "Payments accepted by the API")
IDEMPOTENT_REPLAYS = Counter("payrelay_idempotent_replays_total", "Requests answered from an existing Idempotency-Key")
CALLBACKS_RECEIVED = Counter("payrelay_callbacks_received_total", "Provider callbacks by outcome", ["result"])
ENQUEUE_FAILURES = Counter(
    "payrelay_enqueue_failures_total", "Tasks that could not be published to the broker", ["task"]
)
