"""Shared provider protection (PR-07a): limits, circuit breaker and throttling.

All state lives in PostgreSQL and is checked inside the inference ledger's
claim transaction, so every worker sees the same budget and a request is only
recorded as SENDING if it fits:

- per provider/model limits, global and per tenant: requests per minute,
  tokens per minute (reserved from an estimate, corrected with reported usage)
  and concurrent in-flight requests (the ledger's SENDING attempts);
- a circuit breaker per provider/model: consecutive unknown outcomes (timeouts,
  5xx, disconnections) open it; after a cooldown one probe is allowed
  (HALF_OPEN); success closes it, failure reopens it with doubled cooldown;
- provider throttling: an HTTP 429 sets a shared `throttled_until` from
  Retry-After. 429 does not open the breaker and never makes workers try harder.

A refused call raises `Deferred`: nothing was sent, the job is rescheduled
after `retry_after` and the attempt is refunded, so sustained saturation does
not exhaust accepted jobs (the global job time budget still bounds waiting).
The limiter shares the ledger's database: if it is unavailable, no call is made
(fail closed).

Fixed one-minute windows allow up to twice the limit across a window boundary;
set limits with that margin.
"""
from __future__ import annotations

import email.utils
import json
import math
import os
import time
from uuid import uuid4

FAILURE_THRESHOLD = 5
BASE_COOLDOWN = 30
MAX_COOLDOWN = 300
DEFAULT_OUTPUT_TOKENS = 1500
DEFAULT_429_RETRY = 5.0


class Deferred(Exception):
    """Nothing was sent. Retry after `retry_after` seconds."""
    error_code = "LLM_DEFERRED"
    refund_attempt = True

    def __init__(self, retry_after: float, detail: str = ""):
        super().__init__(detail or self.error_code)
        self.retry_after = max(1.0, min(float(retry_after), 3600.0))


class RateLimited(Deferred):
    error_code = "LLM_RATE_LIMITED"


class ConcurrencyLimited(Deferred):
    error_code = "LLM_CONCURRENCY_LIMITED"


class CircuitOpen(Deferred):
    error_code = "LLM_CIRCUIT_OPEN"


class ProviderThrottled(Deferred):
    error_code = "LLM_THROTTLED"


class LimitsNotConfigured(Deferred):
    """No global limit for a paid provider/model. Not refunded: after the job
    attempt budget the job goes to review instead of waiting forever."""
    error_code = "LLM_LIMITS_NOT_CONFIGURED"
    refund_attempt = False


def parse_retry_after(exc, *, now=None) -> float | None:
    """Seconds from a provider error's Retry-After / retry-after-ms headers."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or getattr(exc, "headers", None) or {}
    try:
        ms = headers.get("retry-after-ms")
        if ms is not None:
            return max(0.0, float(ms) / 1000)
        value = headers.get("retry-after")
    except AttributeError:
        return None
    if value is None:
        return None
    value = str(value).strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    return max(0.0, when.timestamp() - (now if now is not None else time.time()))


def estimate_tokens(request: dict) -> int:
    """Conservative pre-call estimate: ~4 characters per token plus max output."""
    text = json.dumps(request, ensure_ascii=False, separators=(",", ":"))
    output = request.get("max_tokens") if isinstance(request, dict) else None
    output = output if isinstance(output, int) and output > 0 else DEFAULT_OUTPUT_TOKENS
    return math.ceil(len(text) / 4) + output


class ProviderGuard:
    def __init__(self, *, require_limits: bool | None = None):
        if require_limits is None:
            require_limits = os.getenv("FACTURAS_LLM_REQUIRE_LIMITS", "1") != "0"
        self.require_limits = require_limits

    async def admit(self, conn, *, tenant_id, provider, model, attempt_id, tokens) -> dict:
        """Run inside the ledger claim transaction. Raises Deferred or returns the
        reservation recorded on the attempt."""
        await conn.execute("""
            INSERT INTO llm_circuits(provider, model) VALUES (%s,%s) ON CONFLICT DO NOTHING
        """, (provider, model))
        # Lock first, evaluate in a separate statement: under READ COMMITTED a
        # statement that waited for the lock still evaluates its subqueries with
        # the snapshot taken before waiting, and would miss the probe attempt
        # another worker just committed.
        await conn.execute("""
            SELECT 1 FROM llm_circuits WHERE provider=%s AND model=%s FOR UPDATE
        """, (provider, model))
        cur = await conn.execute("""
            SELECT state, open_until > clock_timestamp(),
                   extract(epoch FROM open_until - clock_timestamp()),
                   throttled_until > clock_timestamp(),
                   extract(epoch FROM throttled_until - clock_timestamp()),
                   probe_attempt_id IS NOT NULL AND EXISTS (
                       SELECT 1 FROM llm_attempts a
                       WHERE a.attempt_id=c.probe_attempt_id AND a.status='SENDING')
            FROM llm_circuits c WHERE provider=%s AND model=%s
        """, (provider, model))
        state, still_open, open_left, throttled, throttle_left, probe_busy = await cur.fetchone()
        if throttled:
            raise ProviderThrottled(throttle_left)
        if state == "OPEN" and still_open:
            raise CircuitOpen(open_left)
        if state == "OPEN" or (state == "HALF_OPEN" and not probe_busy):
            await conn.execute("""
                UPDATE llm_circuits SET state='HALF_OPEN', probe_attempt_id=%s,
                    updated_at=clock_timestamp()
                WHERE provider=%s AND model=%s
            """, (attempt_id, provider, model))
        elif state == "HALF_OPEN":
            raise CircuitOpen(2, "half-open probe in flight")

        cur = await conn.execute("""
            SELECT limit_id, tenant_id, rpm, tpm, max_concurrency FROM llm_limits
            WHERE provider=%s AND model=%s AND (tenant_id IS NULL OR tenant_id=%s)
            ORDER BY tenant_id NULLS FIRST FOR UPDATE
        """, (provider, model, tenant_id))
        limits = await cur.fetchall()
        if self.require_limits and not any(row[1] is None for row in limits):
            raise LimitsNotConfigured(60)
        cur = await conn.execute("""
            SELECT date_trunc('minute', clock_timestamp()),
                   extract(epoch FROM date_trunc('minute', clock_timestamp())
                       + interval '1 minute' - clock_timestamp())
        """)
        window, until_next = await cur.fetchone()
        for limit_id, scoped_tenant, rpm, tpm, max_concurrency in limits:
            if max_concurrency is not None:
                cur = await conn.execute("""
                    SELECT count(*) FROM llm_attempts a
                    JOIN llm_inferences i USING (tenant_id, inference_id)
                    WHERE a.status='SENDING' AND i.provider=%s AND i.model=%s
                      AND (%s::uuid IS NULL OR a.tenant_id=%s::uuid)
                """, (provider, model, scoped_tenant, scoped_tenant))
                if (await cur.fetchone())[0] >= max_concurrency:
                    raise ConcurrencyLimited(2)
            if rpm is None and tpm is None:
                continue
            await conn.execute("""
                INSERT INTO llm_limit_windows(limit_id, window_start) VALUES (%s,%s)
                ON CONFLICT DO NOTHING
            """, (limit_id, window))
            cur = await conn.execute("""
                SELECT requests, tokens FROM llm_limit_windows
                WHERE limit_id=%s AND window_start=%s FOR UPDATE
            """, (limit_id, window))
            requests, used_tokens = await cur.fetchone()
            if (rpm is not None and requests + 1 > rpm) or \
                    (tpm is not None and used_tokens + tokens > tpm and used_tokens > 0):
                # A single request larger than the whole TPM still runs alone in
                # an empty window instead of starving forever.
                raise RateLimited(float(until_next) + 0.5)
        for limit_id, _, rpm, tpm, _ in limits:
            if rpm is None and tpm is None:
                continue
            await conn.execute("""
                UPDATE llm_limit_windows SET requests=requests+1, tokens=tokens+%s
                WHERE limit_id=%s AND window_start=%s
            """, (tokens, limit_id, window))
            await conn.execute("""
                DELETE FROM llm_limit_windows
                WHERE limit_id=%s AND window_start < %s - interval '1 hour'
            """, (limit_id, window))
        return {"reserved_tokens": tokens, "window_start": window}

    async def record(self, conn, *, tenant_id, provider, model, attempt_id, outcome,
                     retry_after=None, actual_tokens=None):
        """Update breaker/throttle and correct token reservation. Same transaction
        as the ledger's outcome write."""
        if outcome == "COMPLETED":
            await conn.execute("""
                UPDATE llm_circuits SET state='CLOSED', consecutive_failures=0,
                    cooldown_seconds=%s, open_until=NULL, probe_attempt_id=NULL,
                    updated_at=clock_timestamp()
                WHERE provider=%s AND model=%s
            """, (BASE_COOLDOWN, provider, model))
        elif outcome == "UNKNOWN":
            await conn.execute("""
                UPDATE llm_circuits SET
                    consecutive_failures=consecutive_failures+1,
                    cooldown_seconds=CASE WHEN state='HALF_OPEN'
                        THEN least(%s, cooldown_seconds*2) ELSE cooldown_seconds END,
                    state=CASE WHEN state='HALF_OPEN' OR consecutive_failures+1 >= %s
                        THEN 'OPEN' ELSE state END,
                    open_until=CASE WHEN state='HALF_OPEN'
                        THEN clock_timestamp() + least(%s, cooldown_seconds*2) * interval '1 second'
                        WHEN consecutive_failures+1 >= %s
                        THEN clock_timestamp() + cooldown_seconds * interval '1 second'
                        ELSE open_until END,
                    probe_attempt_id=NULL, updated_at=clock_timestamp()
                WHERE provider=%s AND model=%s
            """, (MAX_COOLDOWN, FAILURE_THRESHOLD, MAX_COOLDOWN, FAILURE_THRESHOLD,
                  provider, model))
        elif outcome == "REJECTED":
            delay = retry_after if retry_after is not None else DEFAULT_429_RETRY
            await conn.execute("""
                UPDATE llm_circuits SET throttled_until=greatest(
                        coalesce(throttled_until, clock_timestamp()),
                        clock_timestamp() + %s * interval '1 second'),
                    probe_attempt_id=CASE WHEN probe_attempt_id=%s THEN NULL
                        ELSE probe_attempt_id END,
                    updated_at=clock_timestamp()
                WHERE provider=%s AND model=%s
            """, (min(max(delay, 1.0), 3600.0), attempt_id, provider, model))
        else:
            # Permanent rejection / invalid output: the provider answered.
            await conn.execute("""
                UPDATE llm_circuits SET probe_attempt_id=NULL, state=CASE
                    WHEN state='HALF_OPEN' THEN 'CLOSED' ELSE state END,
                    consecutive_failures=0, updated_at=clock_timestamp()
                WHERE provider=%s AND model=%s
            """, (provider, model))
        if actual_tokens is not None:
            await conn.execute("""
                UPDATE llm_limit_windows w SET tokens=greatest(0,
                        w.tokens + %s - coalesce(a.reserved_tokens, 0))
                FROM llm_attempts a, llm_limits l
                WHERE a.tenant_id=%s AND a.attempt_id=%s AND w.window_start=a.window_start
                  AND w.limit_id=l.limit_id AND l.provider=%s AND l.model=%s
                  AND (l.tenant_id IS NULL OR l.tenant_id=%s)
            """, (actual_tokens, tenant_id, attempt_id, provider, model, tenant_id))


async def set_limit(pool, *, provider, model, tenant_id=None, rpm=None, tpm=None,
                    max_concurrency=None):
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("""
                INSERT INTO llm_limits(limit_id, provider, model, tenant_id, rpm, tpm,
                                       max_concurrency)
                VALUES (%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (provider, model,
                    coalesce(tenant_id, '00000000-0000-0000-0000-000000000000'::uuid))
                DO UPDATE SET rpm=EXCLUDED.rpm, tpm=EXCLUDED.tpm,
                    max_concurrency=EXCLUDED.max_concurrency, updated_at=now()
            """, (uuid4(), provider, model, tenant_id, rpm, tpm, max_concurrency))


async def _cli(argv=None):
    import argparse
    from uuid import UUID
    from psycopg_pool import AsyncConnectionPool
    parser = argparse.ArgumentParser(prog="python -m facturas.provider_guard")
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("set-limit")
    s.add_argument("--provider", required=True)
    s.add_argument("--model", required=True)
    s.add_argument("--tenant", type=UUID)
    s.add_argument("--rpm", type=int)
    s.add_argument("--tpm", type=int)
    s.add_argument("--concurrency", type=int)
    sub.add_parser("status")
    args = parser.parse_args(argv)
    async with AsyncConnectionPool(os.environ["FACTURAS_DATABASE_URL"], min_size=1,
                                   max_size=1, open=False) as pool:
        await pool.wait(timeout=10)
        if args.command == "set-limit":
            await set_limit(pool, provider=args.provider, model=args.model,
                            tenant_id=args.tenant, rpm=args.rpm, tpm=args.tpm,
                            max_concurrency=args.concurrency)
        async with pool.connection() as conn:
            cur = await conn.execute("""
                SELECT provider, model, state, consecutive_failures, open_until,
                       throttled_until FROM llm_circuits ORDER BY 1, 2""")
            names = [c.name for c in cur.description]
            print(json.dumps([dict(zip(names, r)) for r in await cur.fetchall()],
                             default=str, indent=2))


if __name__ == "__main__":
    import asyncio
    asyncio.run(_cli())
