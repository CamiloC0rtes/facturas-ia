"""PR-06 gates: durable inference ledger. Deterministic fake provider, no paid calls."""
import asyncio
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from facturas.checkpoints import CheckpointRepository, InferenceOutcomeUnknown
from facturas.jobs import JobRepository, LostLease
from facturas.ledger import (
    InferenceLedger, Price, PriceTable, RetryNotAllowed, classify, fingerprint,
)
from facturas.models import FacturaExtraida
from facturas.worker import PipelineProcessor, Worker
from test_checkpoints import (  # shared helpers and fixtures
    InlineOCR, Message, admit, dsn, expire_lease, job_row, make_ready, run,  # noqa: F401
)

RAW = {key: {"valor": None, "evidencia": None} for key in FacturaExtraida.CAMPOS}
PRICES = PriceTable({"fake_llm/fake-1": Price(Decimal("0.40"), Decimal("1.60"), "USD", "test")})


class HTTPError(Exception):
    def __init__(self, status_code):
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


class FakeProvider:
    """Ledger-protocol adapter. Each send pops the next behaviour (default: success)."""
    nombre = "fake_llm"
    modelo = "fake-1"
    prompt_version = "p1"

    def __init__(self, *behaviors):
        self.behaviors = list(behaviors)
        self.calls = 0

    @staticmethod
    def contenido_texto(texto):
        return f"<factura>{texto}</factura>"

    def build_request(self, contenido, *, vision=False):
        return {"model": self.modelo, "temperature": 0, "messages": [contenido]}

    async def send(self, request):
        self.calls += 1
        behavior = self.behaviors.pop(0) if self.behaviors else None
        if behavior is not None:
            outcome = await behavior()
            if outcome is not None:
                return outcome
        return SimpleNamespace(raw=RAW, usage={"input_tokens": 1200, "output_tokens": 300},
                               id=f"req_{self.calls}")

    @staticmethod
    def parse(resp):
        if getattr(resp, "invalid", False):
            raise ValueError("schema violation")
        return resp.raw, resp.usage, resp.id


def raises(exc):
    async def behavior():
        raise exc
    return behavior


async def hang():
    await asyncio.Event().wait()


def worker(pool, provider, ledger=None):
    ledger = ledger or InferenceLedger(pool, PRICES)
    return Worker(JobRepository(pool), PipelineProcessor(
        InlineOCR(), provider, CheckpointRepository(pool), ledger))


async def handle(w, tenant, job_id):
    message = Message(tenant, job_id)
    await w.handle(message)
    return message.actions


async def inference(pool, tenant):
    async with pool.connection() as conn:
        cur = await conn.execute("""SELECT inference_id, status, reuse_count FROM llm_inferences
            WHERE tenant_id=%s""", (tenant,))
        return await cur.fetchall()


async def attempts(pool, tenant):
    async with pool.connection() as conn:
        cur = await conn.execute("""SELECT status, cost_status, cost_amount::text, input_tokens,
            provider_request_id FROM llm_attempts WHERE tenant_id=%s ORDER BY started_at""",
                                 (tenant,))
        return await cur.fetchall()


# ------------------------------------------------------------------ unit
def test_classification_is_conservative():
    assert classify(HTTPError(429)) == "REJECTED"
    assert classify(HTTPError(400)) == "REJECTED_PERMANENT"
    assert classify(HTTPError(401)) == "REJECTED_PERMANENT"
    for unknown in (HTTPError(408), HTTPError(409), HTTPError(500), HTTPError(503),
                    TimeoutError(), ConnectionResetError(), RuntimeError()):
        assert classify(unknown) == "UNKNOWN"


def test_fingerprint_covers_the_exact_request():
    base = fingerprint("openai", "m", "v2", "s1", {"temperature": 0, "messages": ["a"]})
    assert base == fingerprint("openai", "m", "v2", "s1", {"messages": ["a"], "temperature": 0})
    for other in (fingerprint("claude", "m", "v2", "s1", {"temperature": 0, "messages": ["a"]}),
                  fingerprint("openai", "m2", "v2", "s1", {"temperature": 0, "messages": ["a"]}),
                  fingerprint("openai", "m", "v3", "s1", {"temperature": 0, "messages": ["a"]}),
                  fingerprint("openai", "m", "v2", "s2", {"temperature": 0, "messages": ["a"]}),
                  fingerprint("openai", "m", "v2", "s1", {"temperature": 1, "messages": ["a"]}),
                  fingerprint("openai", "m", "v2", "s1", {"temperature": 0, "messages": ["b"]})):
        assert other != base


def test_unknown_cost_is_never_zero(monkeypatch):
    assert PRICES.estimate("fake_llm", "fake-1", {"input_tokens": 1200, "output_tokens": 300}) \
        == ("ESTIMATED", Decimal("0.00096"), "USD", "test")
    assert PRICES.estimate("fake_llm", "other", {"input_tokens": 1, "output_tokens": 1})[0] \
        == "UNKNOWN"
    assert PRICES.estimate("fake_llm", "fake-1", {"input_tokens": None, "output_tokens": 3}) \
        == ("UNKNOWN", None, None, None)
    monkeypatch.setenv("FACTURAS_LLM_PRICES", '{"a/b": {"input_per_million": "x"}}')
    with pytest.raises(ValueError):
        PriceTable.from_env()


# ------------------------------------------------------------------ PostgreSQL
def test_success_reuse_across_jobs_and_restarts_with_costs(dsn):
    async def scenario(pool):
        tenant, provider = uuid4(), FakeProvider()
        first = await admit(pool, tenant)
        assert await handle(worker(pool, provider), tenant, first) == ["ack"]
        status, error, *_ = await job_row(pool, tenant, first)
        assert status == "REVIEW_REQUIRED" and error is None  # domain review, not LLM
        assert await attempts(pool, tenant) == [
            ("COMPLETED", "ESTIMATED", "0.00096", 1200, "req_1")]

        # Same document, new job and a fresh ledger instance ("restart"): reused.
        for _ in range(2):
            job_id = await admit(pool, tenant)
            assert await handle(worker(pool, provider, InferenceLedger(pool, PRICES)),
                                tenant, job_id) == ["ack"]
        assert provider.calls == 1
        (_, status, reuses), = await inference(pool, tenant)
        assert (status, reuses) == ("COMPLETED", 2)

        # Another tenant never reuses this tenant's inference.
        other = uuid4()
        await handle(worker(pool, provider), other, await admit(pool, other))
        assert provider.calls == 2

        summary, = await InferenceLedger(pool).cost_summary(tenant)
        assert (summary["attempts"], summary["unknown_cost"], summary["reuses"]) == (1, 0, 2)
        assert summary["known_or_estimated_cost"] == Decimal("0.00096")
        assert summary["currencies"] == ["USD"]

    run(dsn, scenario)


def test_response_is_kept_when_job_lease_is_lost_and_reused_on_retry(dsn):
    async def scenario(pool):
        tenant = uuid4()
        job_id = await admit(pool, tenant)

        async def lose_lease_while_waiting():
            await expire_lease(pool, tenant, job_id)  # worker stalls during the call

        provider = FakeProvider(lose_lease_while_waiting)
        jobs = JobRepository(pool)
        processor = PipelineProcessor(InlineOCR(), provider, CheckpointRepository(pool),
                                      InferenceLedger(pool, PRICES))
        job = await jobs.claim(tenant, job_id, checkpointed=True)
        with pytest.raises(LostLease):  # EXTRACTED checkpoint is fenced
            await processor(job)
        assert [a[0] for a in await attempts(pool, tenant)] == ["COMPLETED"]  # paid, kept

        assert await jobs.recover_expired() >= 1
        status, error, *_ = await job_row(pool, tenant, job_id)
        assert (status, error) == ("RETRY_PENDING", "WORKER_LEASE_EXPIRED")
        await make_ready(pool, tenant, job_id)
        await handle(worker(pool, provider), tenant, job_id)
        assert provider.calls == 1
        assert (await job_row(pool, tenant, job_id))[0] == "REVIEW_REQUIRED"

    run(dsn, scenario)


@pytest.mark.parametrize("crash_point", ["after_intent", "during_send", "before_persist"])
def test_crash_with_request_possibly_sent_is_unknown_and_blocks_reuse(dsn, crash_point):
    async def scenario(pool):
        tenant, jobs = uuid4(), JobRepository(pool)
        job_id = await admit(pool, tenant)
        job = await jobs.claim(tenant, job_id, checkpointed=True)
        ledger = InferenceLedger(pool, PRICES)
        provider = FakeProvider(hang) if crash_point == "during_send" else FakeProvider()
        if crash_point == "before_persist":
            async def stuck(*args, **kwargs):
                await hang()
            ledger._complete = stuck  # response received, never persisted
        processor = PipelineProcessor(InlineOCR(), provider, CheckpointRepository(pool), ledger)
        if crash_point == "after_intent":
            # Hard crash right after the SENDING attempt commits: no handler runs.
            await ledger._claim(job, "f" * 64, "fake_llm", "fake-1", "p1", "s")
        else:
            task = asyncio.create_task(processor(job))
            while not await attempts(pool, tenant):
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        await expire_lease(pool, tenant, job_id)
        assert await jobs.recover_expired() >= 1
        status, error, *_ = await job_row(pool, tenant, job_id)
        assert (status, error) == ("REVIEW_REQUIRED", "LLM_OUTCOME_UNKNOWN")
        assert [a[0] for a in await attempts(pool, tenant)] == ["UNKNOWN"]
        assert [i[1] for i in await inference(pool, tenant)] == ["UNKNOWN"]
        assert (await attempts(pool, tenant))[0][1] == "UNKNOWN"  # cost unknown, not 0

        if crash_point != "after_intent":
            # Another job for the same document must not pay again.
            other = await admit(pool, tenant)
            fresh = FakeProvider()
            await handle(worker(pool, fresh), tenant, other)
            assert fresh.calls == 0
            assert (await job_row(pool, tenant, other))[:2] == (
                "REVIEW_REQUIRED", "LLM_OUTCOME_UNKNOWN")

    run(dsn, scenario)


def test_timeout_needs_audited_authorization_within_budget(dsn):
    async def scenario(pool):
        tenant = uuid4()
        provider = FakeProvider(raises(TimeoutError()))
        job_id = await admit(pool, tenant)
        await handle(worker(pool, provider), tenant, job_id)
        assert (await job_row(pool, tenant, job_id))[:2] == (
            "REVIEW_REQUIRED", "LLM_OUTCOME_UNKNOWN")
        (inference_id, status, _), = await inference(pool, tenant)
        assert status == "UNKNOWN"

        ledger = InferenceLedger(pool, PRICES)
        with pytest.raises(ValueError):
            await ledger.authorize_retry(tenant, inference_id, actor="", reason="x")
        reopened = await ledger.authorize_retry(tenant, inference_id, actor="ops@example",
                                                reason="provider status page: no charge")
        assert reopened == [job_id]
        status, error, *_ = await job_row(pool, tenant, job_id)
        assert (status, error) == ("RETRY_PENDING", "LLM_RETRY_AUTHORIZED")
        async with pool.connection() as conn:
            cur = await conn.execute("""SELECT actor, previous_status FROM
                llm_retry_authorizations WHERE tenant_id=%s""", (tenant,))
            assert await cur.fetchall() == [("ops@example", "UNKNOWN")]

        await handle(worker(pool, provider), tenant, job_id)
        assert provider.calls == 2
        assert (await job_row(pool, tenant, job_id))[:2] == ("REVIEW_REQUIRED", None)
        assert [a[0] for a in await attempts(pool, tenant)] == [
            "UNKNOWN_ACKNOWLEDGED", "COMPLETED"]
        with pytest.raises(RetryNotAllowed):  # nothing to authorize once completed
            await ledger.authorize_retry(tenant, inference_id, actor="ops", reason="again")

        # Budget: an inference that already used its attempts cannot be authorized.
        other_tenant = uuid4()
        failing = FakeProvider(raises(ConnectionResetError()))
        await handle(worker(pool, failing), other_tenant, await admit(pool, other_tenant))
        (stuck_id, _, _), = await inference(pool, other_tenant)
        async with pool.connection() as conn:
            await conn.execute("UPDATE llm_inferences SET max_attempts=1 WHERE tenant_id=%s",
                               (other_tenant,))
        with pytest.raises(RetryNotAllowed):
            await ledger.authorize_retry(other_tenant, stuck_id, actor="ops", reason="x")

    run(dsn, scenario)


def test_provider_rejections_and_invalid_output(dsn):
    async def scenario(pool):
        # 429: confirmed not processed -> safe delayed retry, then success.
        tenant = uuid4()
        provider = FakeProvider(raises(HTTPError(429)))
        job_id = await admit(pool, tenant)
        await handle(worker(pool, provider), tenant, job_id)
        assert (await job_row(pool, tenant, job_id))[0] == "RETRY_PENDING"
        await make_ready(pool, tenant, job_id)
        await handle(worker(pool, provider), tenant, job_id)
        assert provider.calls == 2
        assert [(a[0], a[1]) for a in await attempts(pool, tenant)] == [
            ("REJECTED", "UNKNOWN"), ("COMPLETED", "ESTIMATED")]
        summary, = await InferenceLedger(pool).cost_summary(tenant)
        assert (summary["attempts"], summary["unknown_cost"]) == (2, 1)

        # 400: permanent rejection -> review, never called again.
        tenant = uuid4()
        provider = FakeProvider(raises(HTTPError(400)))
        job_id = await admit(pool, tenant)
        await handle(worker(pool, provider), tenant, job_id)
        assert (await job_row(pool, tenant, job_id))[:2] == ("REVIEW_REQUIRED", "LLM_REJECTED")
        await handle(worker(pool, provider), tenant, await admit(pool, tenant))
        assert provider.calls == 1

        # Charged but unusable output -> review; authorization allows one more try.
        tenant = uuid4()

        async def invalid():
            return SimpleNamespace(invalid=True)
        provider = FakeProvider(invalid)
        job_id = await admit(pool, tenant)
        await handle(worker(pool, provider), tenant, job_id)
        assert (await job_row(pool, tenant, job_id))[:2] == (
            "REVIEW_REQUIRED", "LLM_INVALID_OUTPUT")
        (inference_id, _, _), = await inference(pool, tenant)
        assert await InferenceLedger(pool).authorize_retry(
            tenant, inference_id, actor="ops", reason="prompt fixed upstream") == [job_id]

    run(dsn, scenario)


def test_concurrent_jobs_send_once_and_stale_jobs_cannot_claim(dsn):
    async def scenario(pool):
        tenant, jobs = uuid4(), JobRepository(pool)

        async def slow():
            await asyncio.sleep(0.3)
        provider = FakeProvider(slow)
        ids = [await admit(pool, tenant) for _ in range(3)]
        await asyncio.gather(*(handle(worker(pool, provider), tenant, j) for j in ids))
        assert provider.calls == 1
        states = [(await job_row(pool, tenant, j))[0] for j in ids]
        assert states.count("REVIEW_REQUIRED") == 1 and states.count("RETRY_PENDING") == 2
        for j in ids:
            await make_ready(pool, tenant, j)
            await handle(worker(pool, provider), tenant, j)
        assert provider.calls == 1
        assert [(await job_row(pool, tenant, j))[0] for j in ids] == ["REVIEW_REQUIRED"] * 3

        # A job whose lease expired cannot open a new attempt.
        tenant2 = uuid4()
        job_id = await admit(pool, tenant2)
        stale = await jobs.claim(tenant2, job_id, checkpointed=True)
        await expire_lease(pool, tenant2, job_id)
        with pytest.raises(LostLease):
            await InferenceLedger(pool).execute(
                stale, provider="p", model="m", prompt_version=None, schema_version="s",
                request={}, send=provider.send, parse=provider.parse)
        assert await attempts(pool, tenant2) == []

    run(dsn, scenario)


def test_unknown_exception_surface():
    # The ledger re-uses the checkpoint exception, so worker policy is shared.
    assert issubclass(InferenceOutcomeUnknown, Exception)
