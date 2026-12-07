"""Durable inference ledger (PR-06).

Every external inference is identified inside a tenant by a fingerprint of the
exact canonical request (provider, model, prompt and schema versions,
parameters, content). Protocol:

1. claim (one short transaction, job fencing): reuse a COMPLETED response, or
   refuse when the outcome is UNKNOWN / needs review, or another live attempt
   owns it; otherwise record an attempt as SENDING and commit;
2. send, with no transaction open;
3. persist the raw structured response, usage and cost immediately, before any
   domain validation, fenced by the attempt (not by the job lease: a paid
   response is kept even if the job lost ownership);
4. on failure, classify conservatively. Only a provider-confirmed HTTP
   rejection is known (429 retryable, other 4xx permanent); timeouts,
   disconnections, 5xx, cancellation and crashes are UNKNOWN and are never
   retried automatically. A lease expiry is not evidence that nothing was sent.

UNKNOWN or invalid output is resolved by a human through `authorize_retry`
(audited, budgeted) or stays in review. No exactly-once guarantee towards the
provider is claimed: OpenAI and Anthropic offer no idempotency key for these
endpoints, so a retry after UNKNOWN may be charged twice; that is why it needs
an explicit authorization.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid4

from .checkpoints import InferenceOutcomeUnknown
from .jobs import Job, LostLease
from .provider_guard import Deferred, estimate_tokens, parse_retry_after

logger = logging.getLogger(__name__)


class InferenceBusy(Deferred):
    """Another live attempt owns this inference. Nothing was sent by this job."""
    error_code = "LLM_INFERENCE_BUSY"


class InferenceRequiresReview(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class ProviderRejectedRetryable(Deferred):
    """Provider-confirmed throttling (HTTP 429). Not processed: retry later."""
    error_code = "LLM_PROVIDER_429"


class RetryNotAllowed(Exception):
    pass


def fingerprint(provider, model, prompt_version, schema_version, request) -> str:
    canonical = json.dumps(
        {"v": 1, "provider": provider, "model": model, "prompt_version": prompt_version,
         "schema_version": schema_version, "request": request},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def classify(exc: BaseException) -> str:
    """Attempt status for a failed send. Unknown unless the provider answered."""
    code = getattr(exc, "status_code", None)
    if isinstance(code, int) and not isinstance(code, bool):
        if code == 429:
            return "REJECTED"
        if 400 <= code < 500 and code not in (408, 409):
            return "REJECTED_PERMANENT"
    return "UNKNOWN"


@dataclass(frozen=True)
class Price:
    input_per_million: Decimal
    output_per_million: Decimal
    currency: str
    source: str


class PriceTable:
    """Operator-provided prices. Missing price or usage => cost UNKNOWN, never 0.

    FACTURAS_LLM_PRICES='{"openai/gpt-4.1-mini": {"input_per_million": "0.40",
      "output_per_million": "1.60", "currency": "USD", "source": "pricing page 2026-12"}}'
    """

    def __init__(self, prices: dict[str, Price] | None = None):
        self.prices = prices or {}

    @classmethod
    def from_env(cls):
        text = os.getenv("FACTURAS_LLM_PRICES", "").strip()
        if not text:
            return cls()
        prices = {}
        for key, value in json.loads(text).items():
            try:
                price = Price(Decimal(str(value["input_per_million"])),
                              Decimal(str(value["output_per_million"])),
                              str(value["currency"]), str(value["source"]))
            except (KeyError, InvalidOperation) as exc:
                raise ValueError(f"invalid price entry for {key!r}") from exc
            if min(price.input_per_million, price.output_per_million) < 0 \
                    or len(price.currency) != 3 or not price.currency.isupper():
                raise ValueError(f"invalid price entry for {key!r}")
            prices[key] = price
        return cls(prices)

    def estimate(self, provider, model, usage):
        price = self.prices.get(f"{provider}/{model}")
        tokens_in, tokens_out = (usage or {}).get("input_tokens"), (usage or {}).get("output_tokens")
        if price is None or not isinstance(tokens_in, int) or not isinstance(tokens_out, int):
            return "UNKNOWN", None, None, None
        amount = (Decimal(tokens_in) * price.input_per_million
                  + Decimal(tokens_out) * price.output_per_million) / Decimal(1_000_000)
        return "ESTIMATED", amount, price.currency, price.source


def _int_or_none(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


class InferenceLedger:
    def __init__(self, pool, prices: PriceTable | None = None, *, lease_seconds=300,
                 guard=None):
        if lease_seconds < 1:
            raise ValueError("positive lease required")
        self.pool = pool
        self.prices = prices or PriceTable()
        self.lease_seconds = lease_seconds
        # provider_guard.ProviderGuard: shared limits, breaker and throttling.
        self.guard = guard

    async def execute(self, job: Job, *, provider, model, prompt_version, schema_version,
                      request, send, parse) -> dict:
        """Return the raw structured output, calling the provider at most once
        per authorized attempt."""
        fp = fingerprint(provider, model, prompt_version, schema_version, request)
        action, value = await self._claim(job, fp, provider, model, prompt_version,
                                          schema_version, request)
        if action == "reuse":
            return value
        if action == "raise":
            raise value
        inference_id, attempt_id = value
        try:
            response = await send(request)
        except asyncio.CancelledError:
            # The request may be on the wire. Best effort; the reconciler also
            # turns SENDING into UNKNOWN when the job lease expires.
            try:
                await asyncio.shield(self._fail(job.tenant_id, inference_id, attempt_id,
                                                "UNKNOWN", "CancelledError", None,
                                                provider, model))
            except BaseException:  # noqa: BLE001 - never mask the cancellation
                pass
            raise
        except Exception as exc:
            status = classify(exc)
            retry_after = parse_retry_after(exc) if status == "REJECTED" else None
            await self._fail(job.tenant_id, inference_id, attempt_id, status,
                             type(exc).__name__, getattr(exc, "status_code", None),
                             provider, model, retry_after)
            if status == "REJECTED":
                from .provider_guard import DEFAULT_429_RETRY
                raise ProviderRejectedRetryable(
                    retry_after if retry_after is not None else DEFAULT_429_RETRY) from exc
            if status == "REJECTED_PERMANENT":
                raise InferenceRequiresReview("LLM_REJECTED") from exc
            raise InferenceOutcomeUnknown() from exc
        try:
            raw, usage, request_id = parse(response)
            json.dumps(raw, allow_nan=False)
            if not isinstance(raw, dict):
                raise ValueError("structured output must be an object")
        except Exception as exc:  # noqa: BLE001 - charged but unusable
            await self._fail(job.tenant_id, inference_id, attempt_id, "INVALID_OUTPUT",
                             type(exc).__name__, None, provider, model)
            raise InferenceRequiresReview("LLM_INVALID_OUTPUT") from exc
        await self._complete(job.tenant_id, inference_id, attempt_id, provider, model,
                             raw, usage, request_id)
        return raw

    async def _claim(self, job, fp, provider, model, prompt_version, schema_version,
                     request=None):
        async with self.pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute("""
                    SELECT 1 FROM processing_jobs
                    WHERE tenant_id=%s AND job_id=%s AND status='PROCESSING'
                      AND lease_owner=%s AND version=%s AND lease_until > clock_timestamp()
                    FOR SHARE
                """, (job.tenant_id, job.job_id, job.owner, job.version))
                if await cur.fetchone() is None:
                    raise LostLease()
                await conn.execute("""
                    INSERT INTO llm_inferences(tenant_id, inference_id, fingerprint, provider,
                                               model, prompt_version, schema_version)
                    VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
                """, (job.tenant_id, uuid4(), fp, provider, model, prompt_version,
                      schema_version))
                # Lock, then read in a new statement so subqueries see attempts
                # committed while this transaction waited (READ COMMITTED).
                await conn.execute("""
                    SELECT 1 FROM llm_inferences WHERE tenant_id=%s AND fingerprint=%s
                    FOR UPDATE
                """, (job.tenant_id, fp))
                cur = await conn.execute("""
                    SELECT i.inference_id, i.status, i.lease_until > clock_timestamp(),
                           i.response, i.current_attempt_id, i.max_attempts,
                           (SELECT count(*) FILTER (WHERE a.status <> 'REJECTED')
                            FROM llm_attempts a
                            WHERE a.tenant_id=i.tenant_id AND a.inference_id=i.inference_id)
                    FROM llm_inferences i WHERE i.tenant_id=%s AND i.fingerprint=%s
                """, (job.tenant_id, fp))
                inference_id, status, lease_alive, response, current, max_attempts, used = \
                    await cur.fetchone()
                await conn.execute("""
                    INSERT INTO job_inferences(tenant_id, job_id, inference_id)
                    VALUES (%s,%s,%s) ON CONFLICT DO NOTHING
                """, (job.tenant_id, job.job_id, inference_id))
                if status == "COMPLETED":
                    await conn.execute("""
                        UPDATE llm_inferences SET reuse_count=reuse_count+1
                        WHERE tenant_id=%s AND inference_id=%s
                    """, (job.tenant_id, inference_id))
                    return "reuse", response
                if status == "IN_FLIGHT" and lease_alive:
                    return "raise", InferenceBusy(2)
                if status == "IN_FLIGHT":
                    # Owner vanished after recording intent: it may have been sent.
                    await self._mark_unknown(conn, job.tenant_id, inference_id, current)
                    return "raise", InferenceOutcomeUnknown()
                if status == "UNKNOWN":
                    return "raise", InferenceOutcomeUnknown()
                if status == "INVALID_OUTPUT":
                    return "raise", InferenceRequiresReview("LLM_INVALID_OUTPUT")
                if status == "REJECTED_PERMANENT":
                    return "raise", InferenceRequiresReview("LLM_REJECTED")
                if used >= max_attempts:
                    return "raise", InferenceRequiresReview("LLM_ATTEMPTS_EXHAUSTED")
                attempt_id, token = uuid4(), uuid4()
                reservation = {"reserved_tokens": None, "window_start": None}
                if self.guard is not None:
                    # Raises Deferred (rolling back this claim) when the call does
                    # not fit the shared limits, breaker or provider throttle.
                    reservation = await self.guard.admit(
                        conn, tenant_id=job.tenant_id, provider=provider, model=model,
                        attempt_id=attempt_id, tokens=estimate_tokens(request or {}))
                await conn.execute("""
                    UPDATE llm_inferences SET status='IN_FLIGHT', lease_token=%s,
                        lease_until=clock_timestamp() + %s * interval '1 second',
                        current_attempt_id=%s, updated_at=clock_timestamp()
                    WHERE tenant_id=%s AND inference_id=%s
                """, (token, self.lease_seconds, attempt_id, job.tenant_id, inference_id))
                await conn.execute("""
                    INSERT INTO llm_attempts(tenant_id, attempt_id, inference_id, job_id,
                                             job_version, status, reserved_tokens, window_start)
                    VALUES (%s,%s,%s,%s,%s,'SENDING',%s,%s)
                """, (job.tenant_id, attempt_id, inference_id, job.job_id, job.version,
                      reservation["reserved_tokens"], reservation["window_start"]))
                return "send", (inference_id, attempt_id)

    @staticmethod
    async def _mark_unknown(conn, tenant_id, inference_id, attempt_id):
        await conn.execute("""
            UPDATE llm_attempts SET status='UNKNOWN', error_class='LeaseExpired',
                finished_at=clock_timestamp()
            WHERE tenant_id=%s AND attempt_id=%s AND status='SENDING'
        """, (tenant_id, attempt_id))
        await conn.execute("""
            UPDATE llm_inferences SET status='UNKNOWN', lease_token=NULL, lease_until=NULL,
                updated_at=clock_timestamp()
            WHERE tenant_id=%s AND inference_id=%s AND status='IN_FLIGHT'
        """, (tenant_id, inference_id))

    async def _fail(self, tenant_id, inference_id, attempt_id, status, error_class, http_status,
                    provider=None, model=None, retry_after=None):
        inference_status = "REJECTED" if status == "REJECTED" else status
        async with self.pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("""
                    UPDATE llm_attempts SET status=%s, error_class=%s, http_status=%s,
                        finished_at=clock_timestamp()
                    WHERE tenant_id=%s AND attempt_id=%s AND status IN ('SENDING','UNKNOWN')
                """, (status, error_class, _int_or_none(http_status), tenant_id, attempt_id))
                await conn.execute("""
                    UPDATE llm_inferences SET status=%s, lease_token=NULL, lease_until=NULL,
                        updated_at=clock_timestamp()
                    WHERE tenant_id=%s AND inference_id=%s AND current_attempt_id=%s
                      AND status IN ('IN_FLIGHT','UNKNOWN')
                """, (inference_status, tenant_id, inference_id, attempt_id))
                if self.guard is not None and provider is not None:
                    await self.guard.record(conn, tenant_id=tenant_id, provider=provider,
                                            model=model, attempt_id=attempt_id, outcome=status,
                                            retry_after=retry_after)

    async def _complete(self, tenant_id, inference_id, attempt_id, provider, model, raw,
                        usage, request_id):
        from psycopg.types.json import Jsonb
        usage = {k: _int_or_none((usage or {}).get(k)) for k in ("input_tokens", "output_tokens")}
        cost_status, amount, currency, source = self.prices.estimate(provider, model, usage)
        async with self.pool.connection() as conn:
            async with conn.transaction():
                # Allowed from UNKNOWN too: a late response is evidence, keep it.
                await conn.execute("""
                    UPDATE llm_attempts SET status='COMPLETED', provider_request_id=%s,
                        input_tokens=%s, output_tokens=%s, cost_status=%s, cost_amount=%s,
                        cost_currency=%s, price_source=%s, finished_at=clock_timestamp()
                    WHERE tenant_id=%s AND attempt_id=%s AND status IN ('SENDING','UNKNOWN')
                """, (str(request_id)[:200] if request_id else None, usage["input_tokens"],
                      usage["output_tokens"], cost_status, amount, currency, source,
                      tenant_id, attempt_id))
                cur = await conn.execute("""
                    UPDATE llm_inferences SET status='COMPLETED', response=%s,
                        lease_token=NULL, lease_until=NULL, updated_at=clock_timestamp()
                    WHERE tenant_id=%s AND inference_id=%s AND current_attempt_id=%s
                      AND status IN ('IN_FLIGHT','UNKNOWN')
                """, (Jsonb(raw), tenant_id, inference_id, attempt_id))
                if cur.rowcount != 1:
                    logger.warning("inference %s superseded; response kept on attempt only",
                                   inference_id)
                if self.guard is not None:
                    known = [usage[k] for k in ("input_tokens", "output_tokens")]
                    await self.guard.record(
                        conn, tenant_id=tenant_id, provider=provider, model=model,
                        attempt_id=attempt_id, outcome="COMPLETED",
                        actual_tokens=sum(known) if None not in known else None)

    # ----------------------------------------------------------- operations
    async def authorize_retry(self, tenant_id: UUID, inference_id: UUID, *, actor: str,
                              reason: str) -> list[UUID]:
        """Human decision: allow one more paid attempt after UNKNOWN/INVALID_OUTPUT.

        Audited; refused when the inference budget is exhausted. Reopens the jobs
        waiting in review for this inference (RETRY_PENDING + outbox, same
        transaction). Returns the reopened job ids.
        """
        actor, reason = (actor or "").strip(), (reason or "").strip()
        if not actor or not reason:
            raise ValueError("actor and reason are required")
        async with self.pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute("""
                    SELECT i.status, i.max_attempts,
                           (SELECT count(*) FILTER (WHERE a.status <> 'REJECTED')
                            FROM llm_attempts a
                            WHERE a.tenant_id=i.tenant_id AND a.inference_id=i.inference_id)
                    FROM llm_inferences i WHERE i.tenant_id=%s AND i.inference_id=%s
                    FOR UPDATE
                """, (tenant_id, inference_id))
                row = await cur.fetchone()
                if row is None:
                    raise RetryNotAllowed("inference not found")
                status, max_attempts, used = row
                if status not in ("UNKNOWN", "INVALID_OUTPUT"):
                    raise RetryNotAllowed(f"inference is {status}")
                if used >= max_attempts:
                    raise RetryNotAllowed("inference attempt budget exhausted")
                await conn.execute("""
                    UPDATE llm_attempts SET status='UNKNOWN_ACKNOWLEDGED'
                    WHERE tenant_id=%s AND inference_id=%s AND status IN ('SENDING','UNKNOWN')
                """, (tenant_id, inference_id))
                await conn.execute("""
                    UPDATE llm_inferences SET status='RETRY_AUTHORIZED', lease_token=NULL,
                        lease_until=NULL, updated_at=clock_timestamp()
                    WHERE tenant_id=%s AND inference_id=%s
                """, (tenant_id, inference_id))
                await conn.execute("""
                    INSERT INTO llm_retry_authorizations(tenant_id, authorization_id,
                        inference_id, previous_status, actor, reason)
                    VALUES (%s,%s,%s,%s,%s,%s)
                """, (tenant_id, uuid4(), inference_id, status, actor, reason))
                cur = await conn.execute("""
                    UPDATE processing_jobs j SET status='RETRY_PENDING',
                        error_code='LLM_RETRY_AUTHORIZED', result=NULL,
                        max_attempts=greatest(j.max_attempts, j.attempts + 1),
                        available_at=clock_timestamp(), version=j.version+1,
                        updated_at=clock_timestamp()
                    FROM job_inferences ji
                    WHERE ji.tenant_id=j.tenant_id AND ji.job_id=j.job_id
                      AND ji.tenant_id=%s AND ji.inference_id=%s
                      AND j.status='REVIEW_REQUIRED'
                      AND j.error_code IN ('LLM_OUTCOME_UNKNOWN','LLM_INVALID_OUTPUT')
                    RETURNING j.job_id
                """, (tenant_id, inference_id))
                jobs = [r[0] for r in await cur.fetchall()]
                for job_id in jobs:
                    await conn.execute("""
                        INSERT INTO outbox_events(tenant_id, event_id, job_id, event_type)
                        VALUES (%s,%s,%s,'job.accepted')
                    """, (tenant_id, uuid4(), job_id))
                return jobs

    async def cost_summary(self, tenant_id: UUID) -> list[dict]:
        """Per provider/model. Unknown-cost attempts are counted, never summed as 0."""
        async with self.pool.connection() as conn:
            cur = await conn.execute("""
                SELECT i.provider, i.model, count(*) AS attempts,
                       count(*) FILTER (WHERE a.status='COMPLETED') AS completed,
                       count(*) FILTER (WHERE a.cost_status='UNKNOWN') AS unknown_cost,
                       sum(a.cost_amount) AS known_or_estimated_cost,
                       array_remove(array_agg(DISTINCT a.cost_currency), NULL) AS currencies,
                       sum(a.input_tokens) AS input_tokens, sum(a.output_tokens) AS output_tokens,
                       (SELECT coalesce(sum(x.reuse_count), 0) FROM llm_inferences x
                        WHERE x.tenant_id=i.tenant_id AND x.provider=i.provider
                          AND x.model=i.model) AS reuses
                FROM llm_attempts a JOIN llm_inferences i USING (tenant_id, inference_id)
                WHERE a.tenant_id=%s
                GROUP BY i.tenant_id, i.provider, i.model ORDER BY i.provider, i.model
            """, (tenant_id,))
            names = [c.name for c in cur.description]
            return [dict(zip(names, row)) for row in await cur.fetchall()]


async def _cli(argv=None):
    import argparse
    from psycopg_pool import AsyncConnectionPool
    parser = argparse.ArgumentParser(prog="python -m facturas.ledger")
    sub = parser.add_subparsers(dest="command", required=True)
    auth = sub.add_parser("authorize-retry", help="audited retry after UNKNOWN/INVALID_OUTPUT")
    auth.add_argument("--tenant", required=True, type=UUID)
    auth.add_argument("--inference", required=True, type=UUID)
    auth.add_argument("--actor", required=True)
    auth.add_argument("--reason", required=True)
    costs = sub.add_parser("costs", help="attempts, tokens and cost by provider/model")
    costs.add_argument("--tenant", required=True, type=UUID)
    args = parser.parse_args(argv)
    async with AsyncConnectionPool(os.environ["FACTURAS_DATABASE_URL"], min_size=1, max_size=2,
                                   open=False) as pool:
        await pool.wait(timeout=10)
        ledger = InferenceLedger(pool)
        if args.command == "authorize-retry":
            jobs = await ledger.authorize_retry(args.tenant, args.inference,
                                                actor=args.actor, reason=args.reason)
            print(json.dumps({"reopened_jobs": [str(j) for j in jobs]}))
        else:
            print(json.dumps(await ledger.cost_summary(args.tenant), default=str, indent=2))


if __name__ == "__main__":
    asyncio.run(_cli())
