# System backpressure and operations (PR-07b)

Requires migrations 001–006. Builds on docs/provider-protection.md.

## Admission backpressure

`POST /v2/facturas` checks quotas inside the admission transaction, **after**
the idempotent replay: a retried request with a known key always gets its
existing job back (202, `replayed: true`), even under saturation. A refused
request stores nothing and can be retried with the same key.

| Condition (non-terminal jobs) | Response | Retry-After | Setting (default) |
|---|---|---|---|
| Tenant has too many active jobs | 429 | 30 | `FACTURAS_MAX_TENANT_BACKLOG` (1000) |
| Tenant's active uploads too large | 429 | 30 | `FACTURAS_MAX_TENANT_BACKLOG_BYTES` (2 GiB) |
| Too many active jobs overall | 503 | 10 | `FACTURAS_MAX_GLOBAL_BACKLOG` (10000) |
| Oldest `PENDING` job older than limit | 503 | 30 | `FACTURAS_MAX_BACKLOG_AGE_SECONDS` (3600) |

429 means "this tenant should slow down"; 503 means "the system cannot take
more right now". `RETRY_PENDING` jobs waiting on purpose (deferrals, backoff)
do not count towards the age signal. Checks are not globally serialized:
concurrent admissions can overshoot a limit by the number of requests in
flight. The upload size limit and the in-process admission concurrency from
PR-03 still apply; the multipart body is still read before these checks
(early body limits are PR-08).

## Readiness

- `GET /health` — liveness: the process answers. No dependency checks.
- `GET /ready` — readiness: 200 when the durable API is disabled (legacy
  endpoint only) or PostgreSQL answers within 2 s and the backlog is under the
  global and age limits; otherwise 503 (`database` or `saturated`, the latter
  with `Retry-After: 10`). Use it for load balancer and orchestrator checks.

## Database safety limits

Service pools (API, worker, relay, DLQ tool) set, per connection:

| Setting | Default | Variable |
|---|---|---|
| `statement_timeout` | 15 s | `FACTURAS_DB_STATEMENT_TIMEOUT_MS` |
| `lock_timeout` | 5 s | `FACTURAS_DB_LOCK_TIMEOUT_MS` |
| `idle_in_transaction_session_timeout` | 30 s | `FACTURAS_DB_IDLE_TX_TIMEOUT_MS` |

Migrations run on their own connection without these limits. Pool sizes stay
small (API = admission concurrency, worker 4, relay 2): total connections =
sum over replicas; size PostgreSQL `max_connections` accordingly before adding
replicas. A timeout is an ordinary failure: the worker's checkpoint policy
retries or reviews; the API answers 503 and the client retries with its key.

## Reconciliation without notification storms

The reconciler still re-notifies `PENDING`/`RETRY_PENDING` jobs whose last
notification is old (lost or dead-lettered messages), but the quiet period now
doubles with each notification the job already received: 120 s, 240 s,
480 s … capped at 1 h, with at most 100 jobs per 5 s sweep. A large backlog
that is merely slow no longer receives a new duplicate message every two
minutes.

## Dead-letter queue: audited, database-driven replay

```bash
python -m facturas.dlq inspect
python -m facturas.dlq replay --actor ops@example.com --reason "relay outage 14:00" \
    [--limit 100] [--discard-invalid]
```

The DLQ is diagnostic; PostgreSQL decides. For each dead message, one
transaction records an audit row (`dlq_replays`: actor, reason, message id,
body SHA-256, ids, job status, outcome) and, only for a job still
`PENDING`/`RETRY_PENDING` without an unpublished event, creates a fresh outbox
event. The message is acknowledged after the commit.

| Job state | Outcome |
|---|---|
| waiting | `REQUEUED_VIA_OUTBOX` |
| `PROCESSING` | `DISCARDED_IN_PROGRESS` (lease and reconciler own it) |
| terminal | `DISCARDED_TERMINAL` |
| unknown job | `DISCARDED_UNKNOWN_JOB` |
| unreadable body | run stops and the message stays, unless `--discard-invalid` → `DISCARDED_INVALID` |

Messages are never pushed back to the work queue as they are, so a poison
message cannot loop. Access is whoever holds the database and broker
credentials; the actor is recorded, not authenticated (PR-08).

## Shutdown with a deadline

On SIGTERM/SIGINT the worker stops taking messages and lets the active one
finish for `FACTURAS_SHUTDOWN_GRACE_SECONDS` (default 30). After that it is
cancelled: the message stays unacknowledged and is redelivered, the lease
expires and the reconciler applies the checkpoint/ledger policy (a request
possibly sent to a provider becomes `UNKNOWN`, never retried blindly). Native
OCR already running cannot be interrupted; the OCR pool shutdown waits for it,
and its slot is only released when the process task really ends.

## Validation

`tests/test_backpressure.py` (CI `postgres`): tenant job and byte quotas,
global and age limits, nothing stored on refusal, idempotent replay under
saturation, other tenants unaffected; API 429/503 with `Retry-After`,
`/ready` saturated vs `/health`; renotification spacing (120 s, 480 s, 1 h
cap); `lock_timeout` effective on service pools; shutdown grace drains,
cancels and propagates failures. `tests/test_dlq.py` (CI `delivery`, real
RabbitMQ): every outcome, invalid message kept until an explicit discard,
audit rows, DLQ empty at the end.

## Not yet

CPU/memory limits per container and replica sizing (PR-10/11); metrics and
alerts for backlog, deferrals and DLQ (PR-09); authenticated operators and
early multipart limits (PR-08).
