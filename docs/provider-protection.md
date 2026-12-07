# Provider protection (PR-07a)

Requires migrations 001–005. Builds on docs/inference-ledger.md. All state is
in PostgreSQL and is evaluated inside the ledger's claim transaction, so every
worker replica shares the same limits, breaker and throttle, and a request is
only recorded as `SENDING` when it fits. No Redis: one fewer service for a
pilot; revisit if limiter contention shows up in PR-10 measurements.

## Limits

```bash
# Global limit for a provider/model (required before any paid call)
python -m facturas.provider_guard set-limit --provider openai --model gpt-4.1-mini \
    --rpm 300 --tpm 150000 --concurrency 4
# Optional tighter limit for one tenant (both apply)
python -m facturas.provider_guard set-limit --provider openai --model gpt-4.1-mini \
    --tenant <uuid> --rpm 30
python -m facturas.provider_guard status   # breaker and throttle per provider/model
```

| Dimension | How it is enforced |
|---|---|
| Requests per minute | fixed one-minute window per limit row |
| Tokens per minute | reserves `ceil(len(request JSON)/4) + max_tokens` (1500 if absent) before the call; corrected to reported input+output tokens after it. A request larger than the whole TPM may run alone in an empty window instead of starving |
| Concurrency | the ledger's `SENDING` attempts for that provider/model (and tenant, for tenant rows) |

Fixed windows allow up to 2× the limit across a minute boundary; configure
with that margin. With `FACTURAS_LLM_REQUIRE_LIMITS=1` (default) a paid
provider/model without a global limit row is never called: the job is
deferred and, after its attempt budget, goes to review
(`ATTEMPTS_EXHAUSTED`). Rules-only processing does not touch the guard.

## Circuit breaker and throttling

One breaker per provider/model, shared by all tenants and workers:

- `CLOSED` → `OPEN` after 5 consecutive `UNKNOWN` outcomes (timeouts, 5xx,
  disconnections, cancellations); cooldown 30 s;
- after the cooldown, `HALF_OPEN`: exactly one probe request; others wait;
- probe success → `CLOSED` (cooldown reset); probe `UNKNOWN` → `OPEN` with
  doubled cooldown (max 300 s); a permanent rejection or invalid output proves
  the provider answered and closes a half-open breaker;
- HTTP 429 sets a shared `throttled_until` from `retry-after-ms` /
  `Retry-After` (seconds or HTTP date; 5 s if absent, clamped to 1 s–1 h). It
  does not count as a failure, does not open the breaker and does not use the
  inference's paid-attempt budget.

## Deferrals do not consume accepted work

When the guard refuses a call (rate, tokens, concurrency, breaker, throttle,
another live attempt for the same inference, or the provider's 429), nothing
was sent. The worker reschedules the job (`RETRY_PENDING`) after the indicated
time plus up to 20 % jitter and gives the attempt back, so sustained
saturation cannot exhaust accepted jobs. Instead, a global job time budget
(`FACTURAS_JOB_TIME_BUDGET_SECONDS`, default 24 h, measured from admission)
stops any further retry: the job goes to review as `TIME_BUDGET_EXHAUSTED`.

| error_code while waiting | Meaning |
|---|---|
| `LLM_RATE_LIMITED` | RPM/TPM window full; retry at the next minute |
| `LLM_CONCURRENCY_LIMITED` | concurrency limit reached; retry in ~2 s |
| `LLM_CIRCUIT_OPEN` | breaker open or half-open probe in flight |
| `LLM_THROTTLED` | provider asked to slow down (shared Retry-After) |
| `LLM_PROVIDER_429` | this job's request got the 429 |
| `LLM_INFERENCE_BUSY` | another job is sending the same inference |
| `LLM_LIMITS_NOT_CONFIGURED` | no global limit (not refunded) |

The guard uses the same database as the ledger: if it is unavailable no claim
can commit, so no call is made (fail closed).

## Validation

`tests/test_provider_guard.py` (CI `postgres` job, fake provider): Retry-After
parsing and token estimate; paid calls refused without limits; concurrency
limit shared by concurrent workers with refunded attempts; RPM per tenant
alongside the global limit; TPM corrected to real usage and enforced; 429 with
`Retry-After: 7` delays the job and throttles other tenants, never opens the
breaker and three 429s do not spend the paid-attempt budget; breaker opens
after 5 unknowns, refuses without calling, allows a single half-open probe,
closes on success and reopens with doubled cooldown on failure; time budget
stops retries; a deterministic regression for the lock/snapshot race below.

## Concurrency note

Under READ COMMITTED, a `SELECT ... FOR UPDATE` that waits for a lock re-reads
the locked row but evaluates its subqueries with the snapshot taken before
waiting. Decisions that depend on other tables (the half-open probe attempt,
the ledger's attempt count, the job's ledger state) therefore lock in one
statement and read in the next.

## Not yet (PR-07b and later)

Admission backpressure, reconciliation without notification storms, audited
DLQ replay, database timeouts and readiness, shutdown deadline (PR-07b);
metrics and alerts for deferrals and breaker state (PR-09); load measurements
to size limits (PR-10).
