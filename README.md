# PayRelay

![ci](https://github.com/zab18/payrelay/actions/workflows/ci.yml/badge.svg)

An asynchronous mobile-wallet disbursement service built with **FastAPI, Celery, Redis, RabbitMQ, PostgreSQL and Docker**.

A client asks PayRelay to send money to a mobile wallet (bKash/Nagad-style). PayRelay accepts the request at once, hands it to a Celery worker that calls the MFS provider, and later receives the final result through a signed callback from the provider.

The interesting part is not the happy path. It's what happens when things go wrong, which they always do with money:

| What goes wrong | What PayRelay does |
|---|---|
| The client times out and sends the same payment again | **Idempotency-Key**: the retry returns the original payment; nobody is paid twice |
| The provider is down or slow | **Retries with exponential backoff and jitter**; gives up cleanly after N attempts |
| A provider call times out but the provider actually processed it | Our payment id is sent as the **provider's idempotency key**, so the retry can't double-pay |
| A worker crashes mid-task | `acks_late`: the message goes back to the queue; **every task is safe to run twice** |
| The provider sends the same callback twice | Callback `event_id` is a primary key, so **duplicates are a no-op** |
| The callback arrives before our worker has recorded the submission | **Compare-and-set updates**: a final status is never overwritten |
| The broker is down when a payment comes in | The payment is stored as `PENDING`; a **sweeper task** re-queues it |
| Provider outage floods the submit queue | **Queue isolation**: callbacks have their own queue and workers |
| Thousands of clients poll for status | **Pending state served from Redis**, falling back to the database |
| Redis goes down | Graceful degradation: the database unique constraint still guarantees idempotency |

## Architecture

```mermaid
flowchart LR
    C[Client] -- "POST /v1/payments<br/>Idempotency-Key" --> API[FastAPI]
    API -- "row: PENDING" --> PG[(PostgreSQL)]
    API -- "idempotency lock<br/>status cache" --> R[(Redis)]
    API -- submit_payment --> Q1[[RabbitMQ<br/>payments.submit]]
    Q1 --> W1[worker-submit]
    W1 -- "POST /api/disbursements<br/>retries + backoff" --> P[MFS provider]
    P -. "signed callback (later)" .-> API
    API -- process_callback --> Q2[[RabbitMQ<br/>payments.callbacks]]
    Q2 --> W2[worker-callbacks]
    W1 & W2 -- "SUBMITTED / SUCCEEDED / FAILED" --> PG
    W1 & W2 --> R
    B[celery beat] -- "every 60s: requeue stuck" --> Q1
```

**Payment lifecycle:** `PENDING` → `SUBMITTED` → `SUCCEEDED` or `FAILED`. Only `PENDING` and `SUBMITTED` can change; final states are permanent.

## Run it

```bash
cp .env.example .env
docker compose up -d --build
python scripts/demo.py        # fires 20 payments and watches them settle
```

- **Dashboard (start here): http://localhost:8000/** — log in (`admin` / `payrelay`, set in `.env`), send payments, see every part of the system and follow each payment to its final status
  - **Employees:** save people once with their bKash/Nagad/Upay/Rocket number or bank account and salary (one by one, or paste a list)
  - **Bulk payment:** pay many employees with one instruction — each their own salary or the same amount for all — review the total, confirm, and watch every payment settle; failed ones can be re-paid in one click. A double-clicked confirm never pays twice (the batch has its own idempotency key).
- API docs (OpenAPI): http://localhost:8000/docs
- RabbitMQ UI: http://localhost:15672 (guest / guest)
- Prometheus metrics: http://localhost:8000/metrics/
- Logs (JSON, wallet numbers masked, one correlation id per request): `docker compose logs -f worker-submit`

The mock provider fails 30% of requests, declines 10% of payments and sends 20% of callbacks twice, so you can watch every recovery path in the logs. Tune it with `MOCK_*` variables in `docker-compose.yml`.

Scale the outbound workers independently: `docker compose up -d --scale worker-submit=3`.

## API

| Method | Path | Purpose |
|---|---|---|
| POST | `/v1/payments` | Create a payment (requires `Idempotency-Key`). `202` new, `200` replay, `409` in progress, `422` key reused with a different body |
| GET | `/v1/payments/{id}` | Full payment (wallet number masked) |
| GET | `/v1/payments/{id}/status` | Lightweight poll, served from Redis (`X-Cache: HIT/MISS`) |
| POST | `/v1/callbacks/provider` | Provider callback, verified with HMAC-SHA256 (`X-Signature`) |
| GET | `/health/live`, `/health/ready` | Liveness / readiness (checks DB and Redis) |

Every error has the same shape, and its `request_id` matches the `X-Request-ID` header and the `correlation_id` in every log line for that request, including the Celery tasks it started:

```json
{"error": {"code": "PAYMENT_NOT_FOUND", "message": "No payment with this id.", "request_id": "3f2c..."}}
```

## Tests

No Docker needed: tests use SQLite, fakeredis and Celery's eager mode.

```bash
pip install -r requirements-dev.txt
ruff check .
pytest -q
```

The 36 tests cover idempotent replays (including after Redis is flushed), retries and giving up, non-retryable rejections, duplicate and out-of-order callbacks, signature checks, the broker-down sweeper, masking, health checks and a **contract test**: `openapi.json` is a committed snapshot of the API, and the test fails if the API changes without that file being regenerated (`python scripts/export_openapi.py`), so every contract change shows up in code review.

## Where things live

```
app/
  api/v1.py         versioned routes; idempotency flow; callback endpoint
  api/health.py     liveness and readiness
  tasks.py          submit_payment, process_callback, requeue_stuck_payments
  celery_app.py     queues, routing, acks_late, prefetch, beat schedule, correlation-id propagation
  idempotency.py    Redis SET NX lock + request fingerprint
  status_cache.py   pending-state cache in Redis
  provider.py       provider client; temporary vs permanent errors
  middleware.py     X-Request-ID, clean JSON 500s
  errors.py         one error format for everything
  masking.py        wallet-number masking for logs and responses
  security.py       HMAC signature verification
mock_provider/      a flaky fake MFS provider for local runs
```

## Design notes

- **Database is the source of truth; Redis is an accelerator.** Every guarantee (idempotency, dedupe) is enforced by a database constraint. Redis makes the common path fast and never decides correctness on its own.
- **At-least-once delivery, made safe.** `acks_late` means a task may run twice. Instead of trying to prevent that, each task checks state first and uses `UPDATE ... WHERE status IN (open states)`, so a repeat run changes nothing.
- **Provider calls happen outside DB transactions,** so a slow provider never holds a connection or a row lock.
- **Money is stored in paisa as an integer.** `100.5` and `100.50` are the same amount and produce the same request fingerprint.
- **Secure by default:** secrets from the environment (`SecretStr`), wallet numbers masked in logs, responses and stored error messages, the container runs as a non-root user, and validation errors never echo the submitted value back.

## What a production version would add

- Alembic migrations instead of `create_all`
- A transactional outbox table instead of the sweeper, plus a dead-letter queue for poison messages
- Worker-side metrics (celery-exporter) and OpenTelemetry tracing across API → broker → worker
- Encrypting wallet numbers at rest; rate limiting per client
- A daily reconciliation job against the provider's settlement report
- Kafka for publishing payment events to other services (ledger, notifications)
