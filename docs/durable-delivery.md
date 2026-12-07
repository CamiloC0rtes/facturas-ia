# Durable delivery (PR-04)

Requires PR-03 and migration 002. Local development only; do not expose
this stack publicly. Follow docs/durable-admission.md to set PostgreSQL DSN,
tenant and temporary bearer token.

## Run locally (PowerShell)

```powershell
$env:FACTURAS_POSTGRES_PASSWORD = "replace-with-local-password"
$env:FACTURAS_RABBITMQ_PASSWORD = "replace-with-another-local-password"
docker compose -f compose.postgres.yml -f compose.rabbitmq.yml up -d
python -m pip install -e ".[dev,worker]"
$env:FACTURAS_DATABASE_URL = "postgresql://facturas:replace-with-local-password@localhost:5432/facturas"
$env:FACTURAS_AMQP_URL = "amqp://facturas:replace-with-another-local-password@localhost:5672/"
python -m facturas.db
```

Use separate terminals with the corresponding environment variables:
- API: uvicorn facturas.api:app --host 127.0.0.1 --port 8000
- Relay: python -m facturas.relay
- Worker: python -m facturas.worker

Keep the tenant UUID and token stable across restarts. URL-encode credentials.
The worker uses rules by default, not paid inference. Paid providers require
explicit FACTURAS_WORKER_LLM configuration. Since PR-06 every paid call goes
through the durable inference ledger (docs/inference-ledger.md); distributed
quotas and rate limits are still missing (PR-07), so do not enable paid
processing without an approved budget.

## Semantics

POST /v2/facturas commits upload, idempotency key, job and outbox event before 202.
Relay claims one event at a time with a lease, publishes a persistent
notification with stable event_id and requires positive broker confirmation
and mandatory routing before marking published. A crash between confirmation
and database commit may cause duplicate notifications. The worker claims the
job atomically, maintains a heartbeat and commits using owner/version/lease
fencing. It acknowledges after a terminal commit, or acknowledges a duplicate
only when the durable job is known and the reconciler can recover it.
Invalid/failed deliveries are rejected to the DLQ without immediate requeue.

The reconciler is mandatory: it resolves expired processing leases (since
PR-05a, see docs/checkpoints.md: delayed retry only when no external call is
unanswered and budget remains; otherwise human review) and regenerates notifications
for pending jobs whose last confirmed event is older than the grace period.
A lost or dead-lettered notification is not a terminal job failure.
A queue with large backlog can receive additional notifications from this
conservative policy; tune and bound it in the resilience phase.

GET /v2/facturas/{job_id}/resultado returns 409 until terminal and 404 if
not visible to the configured tenant. The terminal envelope includes status,
result and error_code. Since PR-05b (docs/fiscal-finalization.md) the worker
finalizes in one fenced transaction; with the default verification policy
(`none`) every automatic decision still goes to review and no draft is
created. Durable drafts require an explicitly enabled verifier and a complete
DIAN XML; no actual charges. The old endpoint remains unchanged.

Defaults: one active job per worker process, prefetch 1, lease 90 seconds,
heartbeat 20 seconds, processing deadline 180 seconds, reconciler every
5 seconds, pending notification grace 120 seconds. Relay lease 60 seconds,
publish timeout 10 seconds, jittered backoff capped at 300 seconds. OCR uses
a shared process pool; cancellation cannot kill a running native OCR task.
Cooperative shutdown drains the active message; a hard kill leaves a
recoverable lease. No hard process-kill deadline yet.

## Validation and caveats

CI delivery job provisions separate disposable PostgreSQL 16 and RabbitMQ
4.1 services. The integration scenario uses real messages and XML extraction
with no paid inference, forces an expired outbox claim after a positive
confirmation, tests duplicate delivery, lease fencing, reconciliation,
simulated publication failure and actual DLQ routing. It uses direct message
retrieval for deterministic tests; does not prove long-running service
reconnect or hard process-kill recovery. Use only fresh disposable services
when setting FACTURAS_TEST_DELIVERY_DATABASE_URL and FACTURAS_TEST_AMQP_URL.

Quorum queues on one node are not highly available. DLQ is diagnostic;
PostgreSQL is authoritative. No production HA, distributed quotas,
inference ledger, authenticated multi-tenant rollout,
retention or real charge integration yet. Do not deploy this MVP publicly.
