# Durable inference ledger (PR-06)

Requires migrations 001–004. Builds on docs/checkpoints.md and
docs/fiscal-finalization.md. The worker still uses rules by default; paid
providers need explicit `FACTURAS_WORKER_LLM`. Do not enable them without an
approved budget.

## Model

| Table | One row per | Key facts |
|---|---|---|
| `llm_inferences` | logical inference inside a tenant | `fingerprint` (unique per tenant), status, lease, current attempt, attempt budget (3), raw structured `response`, `reuse_count` |
| `llm_attempts` | request that may have left the process | job and job version, status, HTTP status, error class, provider request id, tokens, cost status/amount/currency/price source |
| `job_inferences` | job ↔ inference dependency (also on reuse) | lets the reconciler send a job blocked by an unknown inference to review |
| `llm_retry_authorizations` | human authorization | actor, reason, previous status |

The fingerprint is SHA-256 of canonical JSON with provider, model, prompt
version, output schema version and the exact request the adapter would send
(system prompt, schema, parameters, user content including base64 images).
Key order does not matter; any other change does. The request itself is not
stored. Inferences are never shared across tenants.

## Protocol

Adapters expose `build_request` (pure), `send` (the only network I/O) and
`parse` (raw output, usage, request id). `_inferir` composes them as before,
so the legacy API, CLI and evaluation behave the same. SDK clients keep
`max_retries=0`.

1. **Claim** (one short transaction, job fencing `FOR SHARE`): get or create
   the inference, link the job, then:
   - `COMPLETED` → return the stored response (no call, `reuse_count + 1`);
   - `IN_FLIGHT` with live lease → `InferenceBusy` (nothing sent by this job;
     the job retries later with backoff);
   - `IN_FLIGHT` with expired lease → mark `UNKNOWN` (the owner may have sent);
   - `UNKNOWN`, `INVALID_OUTPUT`, `REJECTED_PERMANENT` → refuse (review);
   - budget used → refuse;
   - otherwise insert an attempt `SENDING`, set `IN_FLIGHT` and commit.
2. **Send** with no transaction open.
3. **Persist** the raw response, tokens and cost right away, before domain
   validation. Fenced by the attempt, not the job lease: a paid response is kept
   even if the job lost ownership, and a late response may complete an inference
   already marked `UNKNOWN`.
4. **Failure** classification:

| Evidence | Attempt / inference | Job outcome |
|---|---|---|
| HTTP 429 from the provider | `REJECTED` | delayed retry (safe) |
| Other 4xx except 408/409 | `REJECTED_PERMANENT` | review `LLM_REJECTED` |
| Timeout, disconnection, 5xx, 408/409, cancellation, any other error | `UNKNOWN` | review `LLM_OUTCOME_UNKNOWN` |
| Parse/schema failure of a received response | `INVALID_OUTPUT` | review `LLM_INVALID_OUTPUT` |
| Worker dies after the `SENDING` commit (before, during or after the call) | `SENDING` → `UNKNOWN` when the job leaves `PROCESSING` | review `LLM_OUTCOME_UNKNOWN` |

A crash between the `SENDING` commit and the actual send is indistinguishable
from a crash after it, so it is `UNKNOWN` too: a missing response is never
treated as proof that nothing was sent.

The job reconciler and worker failures use the same rule as PR-05a, now fed by
the ledger: any attempt of the job still `SENDING`/`UNKNOWN`, or any inference
the job depends on in `UNKNOWN`, `INVALID_OUTPUT` or `REJECTED_PERMANENT`, sends
the job to review with that code. PR-05a `LLM_INTENT` markers without an
extraction still count, for jobs claimed before this change; adapters without
`build_request/send/parse` keep using them.

## Resolving UNKNOWN

OpenAI chat completions and Anthropic messages offer no idempotency key or
request-status lookup for these calls, so the ledger does not reconcile
`UNKNOWN` automatically and does not claim exactly-once towards the provider.
A person decides, e.g. after checking the provider's usage dashboard:

```bash
python -m facturas.ledger authorize-retry --tenant <uuid> --inference <uuid> \
    --actor ops@example.com --reason "usage dashboard shows no charge at 14:02"
```

This runs in one transaction: refuses unless the inference is `UNKNOWN` or
`INVALID_OUTPUT` and its attempt budget remains; marks unknown attempts
`UNKNOWN_ACKNOWLEDGED`; sets `RETRY_AUTHORIZED`; stores the authorization;
and reopens the jobs in review for that inference (`RETRY_PENDING`, one more
job attempt, outbox event). The next attempt may be charged again.

## Costs

`FACTURAS_LLM_PRICES` (JSON, per `provider/model`: `input_per_million`,
`output_per_million`, `currency`, `source`) lets the ledger estimate cost from
reported tokens (`ESTIMATED`). Without a price or tokens the cost is `UNKNOWN`
and stored as NULL, never 0. Rejected and unknown attempts carry `UNKNOWN`
cost. Invalid JSON prices stop the worker at startup.

```bash
python -m facturas.ledger costs --tenant <uuid>
```

reports attempts, completed attempts, attempts with unknown cost, the sum of
estimated cost, currencies, tokens and reuses per provider/model.

## Validation

`tests/test_ledger.py` (CI `postgres` job, fake provider, no paid calls):
conservative classification; fingerprint sensitivity; unknown cost never zero;
reuse across jobs and ledger restarts with cost; no cross-tenant reuse; paid
response kept when the job lease is lost and reused on retry; crash after the
`SENDING` commit, during the call and after receiving but before persisting →
`UNKNOWN`, review, and no new call from another job; timeout → review →
audited authorization → one more call; budget refusal; 429 → retry; 400 →
review without further calls; invalid output → review and authorization;
three concurrent jobs → one call; a stale job cannot open an attempt.

## Not yet

- Distributed RPM/TPM/concurrency budgets, honouring `Retry-After`, circuit
  breaker (PR-07).
- Metrics and alerts for `UNKNOWN`, cost and 429 (PR-09).
- Retention of stored responses (personal data) (PR-08).
