"""PR-07a gates: shared limits, circuit breaker and provider throttling.

Real PostgreSQL, real worker/pipeline/ledger, deterministic fake provider; no
paid calls. Each test uses its own model name because breaker and global limits
are shared per provider/model.
"""
import asyncio
import datetime as dt
from types import SimpleNamespace
from uuid import uuid4

import pytest

from facturas.admission import AdmissionRepository
from facturas.checkpoints import CheckpointRepository
from facturas.jobs import JobRepository
from facturas.ledger import InferenceLedger
from facturas.provider_guard import (
    ProviderGuard, estimate_tokens, parse_retry_after, set_limit,
)
from facturas.worker import PipelineProcessor, Worker
from fiscal_fixtures import pdf_with
from test_checkpoints import (  # shared helpers and fixtures
    FailingRules, InlineOCR, Message, dsn, make_ready, run,  # noqa: F401
)
from test_ledger import PRICES, FakeProvider, HTTPError, raises


class Provider(FakeProvider):
    def __init__(self, *behaviors):
        super().__init__(*behaviors)
        self.modelo = f"m-{uuid4().hex[:10]}"


def worker(pool, provider):
    ledger = InferenceLedger(pool, PRICES, guard=ProviderGuard(require_limits=True))
    return Worker(JobRepository(pool), PipelineProcessor(
        InlineOCR(), provider, CheckpointRepository(pool), ledger))


async def admit_doc(pool, tenant, n):
    pdf = pdf_with(f"Factura de prueba numero {n} emitida para validar limites compartidos "
                   f"del proveedor. Referencia unica {uuid4().hex}.")
    return (await AdmissionRepository(pool).admit(tenant, str(uuid4()), "f.pdf", "pdf",
                                                  pdf)).job_id


async def handle(w, tenant, job_id):
    message = Message(tenant, job_id)
    await w.handle(message)
    assert message.actions == ["ack"]


async def state(pool, tenant, job_id):
    async with pool.connection() as conn:
        cur = await conn.execute("""
            SELECT status, error_code, attempts,
                   extract(epoch FROM available_at - clock_timestamp())
            FROM processing_jobs WHERE tenant_id=%s AND job_id=%s""", (tenant, job_id))
        status, code, attempts, wait = await cur.fetchone()
        return status, code, attempts, float(wait)


async def circuit(pool, provider):
    async with pool.connection() as conn:
        cur = await conn.execute("""
            SELECT state, consecutive_failures, cooldown_seconds,
                   extract(epoch FROM throttled_until - clock_timestamp())
            FROM llm_circuits WHERE provider=%s AND model=%s""",
                                 (provider.nombre, provider.modelo))
        return await cur.fetchone()


async def sql(pool, query, *args):
    async with pool.connection() as conn:
        await conn.execute(query, args)


async def same_minute():
    # Fixed windows: keep rate assertions inside one minute.
    second = dt.datetime.now().second
    if second > 45:
        await asyncio.sleep(61 - second)


# ------------------------------------------------------------------ unit
def test_retry_after_parsing_and_token_estimate():
    def exc(**headers):
        return SimpleNamespace(response=SimpleNamespace(headers=headers))
    assert parse_retry_after(exc(**{"retry-after": "7"})) == 7.0
    assert parse_retry_after(exc(**{"retry-after-ms": "1500", "retry-after": "9"})) == 1.5
    assert parse_retry_after(exc(**{"retry-after": "Thu, 01 Jan 2026 00:00:10 GMT"}),
                             now=dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc).timestamp()) == 10
    assert parse_retry_after(exc(**{"retry-after": "soon"})) is None
    assert parse_retry_after(RuntimeError()) is None
    assert estimate_tokens({"messages": ["x" * 400]}) >= 100 + 1500
    assert estimate_tokens({"messages": ["x" * 400], "max_tokens": 10}) < 200


# ------------------------------------------------------------------ PostgreSQL
def test_paid_calls_require_configured_limits(dsn):
    async def scenario(pool):
        tenant, provider = uuid4(), Provider()
        job_id = await admit_doc(pool, tenant, 1)
        for expected in ("RETRY_PENDING", "RETRY_PENDING", "REVIEW_REQUIRED"):
            await make_ready(pool, tenant, job_id)
            await handle(worker(pool, provider), tenant, job_id)
            assert (await state(pool, tenant, job_id))[0] == expected
        assert (await state(pool, tenant, job_id))[1] == "ATTEMPTS_EXHAUSTED"
        assert provider.calls == 0

    run(dsn, scenario)


def test_concurrency_limit_is_shared_and_deferral_is_free(dsn):
    async def scenario(pool):
        tenant = uuid4()

        async def slow():
            await asyncio.sleep(0.4)
        provider = Provider(slow)
        await set_limit(pool, provider=provider.nombre, model=provider.modelo,
                        rpm=1000, max_concurrency=1)
        first, second = await admit_doc(pool, tenant, 1), await admit_doc(pool, tenant, 2)
        await asyncio.gather(handle(worker(pool, provider), tenant, first),
                             handle(worker(pool, provider), tenant, second))
        assert provider.calls == 1
        states = {j: await state(pool, tenant, j) for j in (first, second)}
        deferred = next(j for j, s in states.items() if s[0] == "RETRY_PENDING")
        status, code, attempts, wait = states[deferred]
        assert (code, attempts) == ("LLM_CONCURRENCY_LIMITED", 0)  # attempt given back
        assert 1.5 < wait < 3
        await make_ready(pool, tenant, deferred)
        await handle(worker(pool, provider), tenant, deferred)
        assert provider.calls == 2

    run(dsn, scenario)


def test_rpm_tpm_and_tenant_scoped_limits(dsn):
    async def scenario(pool):
        await same_minute()
        provider = Provider()
        a, b = uuid4(), uuid4()
        await set_limit(pool, provider=provider.nombre, model=provider.modelo, rpm=100,
                        tpm=1_000_000)
        await set_limit(pool, provider=provider.nombre, model=provider.modelo, tenant_id=a,
                        rpm=2)
        jobs_a = [await admit_doc(pool, a, n) for n in range(3)]
        for job_id in jobs_a:
            await handle(worker(pool, provider), a, job_id)
        assert provider.calls == 2
        status, code, attempts, wait = await state(pool, a, jobs_a[2])
        assert (status, code, attempts) == ("RETRY_PENDING", "LLM_RATE_LIMITED", 0)
        assert 0 < wait <= 61 * 1.2
        for n in range(3):  # tenant B is only bound by the global limit
            await handle(worker(pool, provider), b, await admit_doc(pool, b, 10 + n))
        assert provider.calls == 5

        # Reserved estimates were corrected to reported usage (1200 + 300 per call).
        async with pool.connection() as conn:
            cur = await conn.execute("""
                SELECT w.tokens FROM llm_limit_windows w JOIN llm_limits l USING (limit_id)
                WHERE l.provider=%s AND l.model=%s AND l.tenant_id IS NULL""",
                                     (provider.nombre, provider.modelo))
            assert [r[0] for r in await cur.fetchall()] == [5 * 1500]
        await set_limit(pool, provider=provider.nombre, model=provider.modelo, rpm=100,
                        tpm=5 * 1500 + 100)  # the next estimate no longer fits
        job_id = await admit_doc(pool, b, 99)
        await handle(worker(pool, provider), b, job_id)
        assert (await state(pool, b, job_id))[1] == "LLM_RATE_LIMITED"
        assert provider.calls == 5

    run(dsn, scenario)


def test_429_honours_retry_after_for_everyone_without_spending_budget(dsn):
    async def scenario(pool):
        tenant = uuid4()
        throttle = HTTPError(429)
        throttle.response = SimpleNamespace(headers={"retry-after": "7"})
        provider = Provider(raises(throttle), raises(throttle), raises(throttle))
        await set_limit(pool, provider=provider.nombre, model=provider.modelo, rpm=1000)
        job_id = await admit_doc(pool, tenant, 1)
        await handle(worker(pool, provider), tenant, job_id)
        status, code, attempts, wait = await state(pool, tenant, job_id)
        assert (status, code, attempts) == ("RETRY_PENDING", "LLM_PROVIDER_429", 0)
        assert 6.5 < wait < 9
        assert 6 < (await circuit(pool, provider))[3] <= 7  # shared throttle
        assert (await circuit(pool, provider))[0] == "CLOSED"  # 429 never opens it

        other = await admit_doc(pool, uuid4(), 2)
        other_tenant = (await _tenant(pool, other))
        await handle(worker(pool, provider), other_tenant, other)
        assert (await state(pool, other_tenant, other))[1] == "LLM_THROTTLED"
        assert provider.calls == 1

        # Three 429s do not use the inference's paid-attempt budget.
        for _ in range(3):
            await sql(pool, "UPDATE llm_circuits SET throttled_until=NULL WHERE model=%s",
                      provider.modelo)
            await make_ready(pool, tenant, job_id)
            await handle(worker(pool, provider), tenant, job_id)
        assert provider.calls == 4
        status, code, attempts, _ = await state(pool, tenant, job_id)
        assert (status, attempts) == ("REVIEW_REQUIRED", 1)

    run(dsn, scenario)


async def _tenant(pool, job_id):
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT tenant_id FROM processing_jobs WHERE job_id=%s",
                                 (job_id,))
        return (await cur.fetchone())[0]


def test_breaker_opens_on_unknowns_and_half_open_allows_one_probe(dsn):
    async def scenario(pool):
        tenant = uuid4()
        provider = Provider(*[raises(TimeoutError())] * 5)
        await set_limit(pool, provider=provider.nombre, model=provider.modelo, rpm=1000)
        for n in range(5):
            job_id = await admit_doc(pool, tenant, n)
            await handle(worker(pool, provider), tenant, job_id)
            assert (await state(pool, tenant, job_id))[1] == "LLM_OUTCOME_UNKNOWN"
        assert (await circuit(pool, provider))[:2] == ("OPEN", 5)

        blocked = await admit_doc(pool, tenant, 10)
        await handle(worker(pool, provider), tenant, blocked)
        status, code, attempts, wait = await state(pool, tenant, blocked)
        assert (code, attempts) == ("LLM_CIRCUIT_OPEN", 0) and 20 < wait < 40
        assert provider.calls == 5

        # Cooldown over: only one probe while HALF_OPEN.
        await sql(pool, """UPDATE llm_circuits SET open_until=clock_timestamp()-interval '1 s'
                  WHERE model=%s""", provider.modelo)

        async def slow():
            await asyncio.sleep(0.4)
        provider.behaviors = [slow]
        await make_ready(pool, tenant, blocked)
        extra = await admit_doc(pool, tenant, 11)
        await asyncio.gather(handle(worker(pool, provider), tenant, blocked),
                             handle(worker(pool, provider), tenant, extra))
        assert provider.calls == 6
        assert (await circuit(pool, provider))[:2] == ("CLOSED", 0)
        codes = {(await state(pool, tenant, j))[1] for j in (blocked, extra)}
        assert "LLM_CIRCUIT_OPEN" in codes  # the other one waited for the probe

        # A failed probe reopens with a doubled cooldown.
        await sql(pool, """UPDATE llm_circuits SET state='OPEN', consecutive_failures=5,
                  open_until=clock_timestamp()-interval '1 s' WHERE model=%s""", provider.modelo)
        provider.behaviors = [raises(ConnectionResetError())]
        await handle(worker(pool, provider), tenant, await admit_doc(pool, tenant, 12))
        assert (await circuit(pool, provider))[0] == "OPEN"
        assert (await circuit(pool, provider))[2] == 60

    run(dsn, scenario)


def test_global_time_budget_stops_retries(dsn):
    async def scenario(pool):
        tenant = uuid4()
        job_id = await admit_doc(pool, tenant, 1)
        await sql(pool, """UPDATE processing_jobs SET created_at=clock_timestamp()-interval '2 days'
                  WHERE job_id=%s""", job_id)
        w = Worker(JobRepository(pool), PipelineProcessor(
            InlineOCR(), FailingRules(1), CheckpointRepository(pool)))
        await handle(w, tenant, job_id)
        assert (await state(pool, tenant, job_id))[:2] == (
            "REVIEW_REQUIRED", "TIME_BUDGET_EXHAUSTED")
        with pytest.raises(ValueError):
            JobRepository(pool, time_budget_seconds=0)

    run(dsn, scenario)


def test_probe_committed_while_waiting_for_the_lock_is_seen(dsn):
    """Regression: a worker blocked on the circuit row lock must see the probe
    attempt another worker committed meanwhile (READ COMMITTED snapshot)."""
    async def scenario(pool):
        from facturas.provider_guard import CircuitOpen
        provider, tenant = Provider(), uuid4()
        guard = ProviderGuard(require_limits=False)
        job_id = await admit_doc(pool, tenant, 1)
        job = await JobRepository(pool).claim(tenant, job_id, checkpointed=True)
        await sql(pool, """INSERT INTO llm_circuits(provider, model, state, consecutive_failures,
                  open_until) VALUES (%s, %s, 'OPEN', 5, clock_timestamp() - interval '1 s')""",
                  provider.nombre, provider.modelo)
        probe, inference = uuid4(), uuid4()

        async def second_worker():
            async with pool.connection() as conn:
                async with conn.transaction():
                    await guard.admit(conn, tenant_id=tenant, provider=provider.nombre,
                                      model=provider.modelo, attempt_id=uuid4(), tokens=1)

        async with pool.connection() as first:
            async with first.transaction():
                # The first worker holds the row lock before changing anything, so
                # the second one gets past its upsert and blocks inside the
                # circuit SELECT ... FOR UPDATE (the racy statement).
                await first.execute("""SELECT 1 FROM llm_circuits WHERE provider=%s
                    AND model=%s FOR UPDATE""", (provider.nombre, provider.modelo))
                waiting = asyncio.create_task(second_worker())
                await asyncio.sleep(0.3)
                assert not waiting.done()  # blocked on the circuit row
                await guard.admit(first, tenant_id=tenant, provider=provider.nombre,
                                  model=provider.modelo, attempt_id=probe, tokens=1)
                await first.execute("""INSERT INTO llm_inferences(tenant_id, inference_id,
                    fingerprint, provider, model, schema_version)
                    VALUES (%s, %s, %s, %s, %s, 's')""",
                    (tenant, inference, uuid4().hex * 2, provider.nombre, provider.modelo))
                await first.execute("""INSERT INTO llm_attempts(tenant_id, attempt_id,
                    inference_id, job_id, job_version, status)
                    VALUES (%s, %s, %s, %s, %s, 'SENDING')""",
                    (tenant, probe, inference, job_id, job.version))
        with pytest.raises(CircuitOpen):
            await waiting

    run(dsn, scenario)
