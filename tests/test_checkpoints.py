"""PR-05a gates against an explicitly designated disposable PostgreSQL DB.

OCR runs in-process (same functions as OCRPool) and the external provider is a
deterministic fake: no paid calls.
"""
import asyncio
import json
import os
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from facturas.admission import AdmissionRepository
from facturas.checkpoints import (
    CheckpointRepository, DurableStages, InferenceOutcomeUnknown, JobCheckpoints,
)
from facturas.db import migrate
from facturas.extractores import ExtractorReglas
from facturas.jobs import JobRepository, LostLease
from facturas.models import Campo, FacturaExtraida
from facturas.worker import PipelineProcessor, Worker

PDF = (Path(__file__).resolve().parent.parent / "samples" / "factura_nativa.pdf").read_bytes()


@pytest.fixture
def dsn():
    value = os.getenv("FACTURAS_TEST_DATABASE_URL")
    if not value:
        pytest.skip("requires disposable PostgreSQL database")
    return value


def run(dsn, scenario):
    async def main():
        from psycopg_pool import AsyncConnectionPool
        await migrate(dsn)
        async with AsyncConnectionPool(dsn, min_size=1, max_size=6, open=False) as pool:
            await pool.wait()
            await scenario(pool)
    asyncio.run(main())


class InlineOCR:
    """Same functions as OCRPool, in a thread, with call counting."""

    def __init__(self):
        self.calls = Counter()

    async def run(self, function, *args):
        self.calls[function.__name__] += 1
        return await asyncio.to_thread(function, *args)

    async def extraer_texto(self, pdf):
        from facturas.texto import extraer_texto
        return await self.run(extraer_texto, pdf)

    async def imagenes_pdf(self, pdf):
        from facturas.texto import imagenes_pdf
        return await self.run(imagenes_pdf, pdf)

    async def ocr_alternativo(self, pdf):
        from facturas.texto import ocr_alternativo
        return await self.run(ocr_alternativo, pdf)


class FakeLLM:
    """External-provider stand-in. `behavior` runs after the request is 'sent'."""
    nombre = "fake_llm"
    modelo = "fake-1"

    def __init__(self, behavior=None, prompt_version="p1"):
        self.behavior = behavior
        self.prompt_version = prompt_version
        self.calls = 0

    async def extraer(self, texto):
        self.calls += 1
        if self.behavior is not None:
            await self.behavior()
        return ExtractorReglas().extraer(texto)


class FailingRules(ExtractorReglas):
    """Local, deterministic stage failing the first `failures` times."""

    def __init__(self, failures):
        self.failures = failures

    def extraer(self, texto):
        if self.failures:
            self.failures -= 1
            raise RuntimeError("simulated local failure")
        return super().extraer(texto)


class Message:
    def __init__(self, tenant, job_id):
        self.body = json.dumps({"event_id": str(uuid4()), "tenant_id": str(tenant),
                                "job_id": str(job_id), "event_type": "job.accepted",
                                "schema_version": 1}).encode()
        self.processed = False
        self.actions = []

    async def ack(self):
        self.actions.append("ack")
        self.processed = True

    async def reject(self, requeue=False):
        self.actions.append(("reject", requeue))
        self.processed = True


async def admit(pool, tenant):
    return (await AdmissionRepository(pool).admit(tenant, str(uuid4()), "f.pdf", "pdf", PDF)).job_id


async def job_row(pool, tenant, job_id):
    async with pool.connection() as conn:
        cur = await conn.execute("""
            SELECT status, error_code, attempts, result IS NOT NULL,
                   available_at > clock_timestamp()
            FROM processing_jobs WHERE tenant_id=%s AND job_id=%s
        """, (tenant, job_id))
        return await cur.fetchone()


async def pending_events(pool, tenant, job_id):
    async with pool.connection() as conn:
        cur = await conn.execute("""
            SELECT count(*) FROM outbox_events
            WHERE tenant_id=%s AND job_id=%s AND published_at IS NULL
        """, (tenant, job_id))
        return (await cur.fetchone())[0]


async def stages(pool, tenant, job_id):
    async with pool.connection() as conn:
        cur = await conn.execute("""
            SELECT stage FROM stage_artifacts WHERE tenant_id=%s AND job_id=%s ORDER BY stage
        """, (tenant, job_id))
        return [r[0] for r in await cur.fetchall()]


async def expire_lease(pool, tenant, job_id):
    async with pool.connection() as conn:
        await conn.execute("""
            UPDATE processing_jobs SET lease_until=clock_timestamp()-interval '1 second'
            WHERE tenant_id=%s AND job_id=%s""", (tenant, job_id))


async def make_ready(pool, tenant, job_id):
    # Skip the retry backoff instead of sleeping.
    async with pool.connection() as conn:
        await conn.execute("""
            UPDATE processing_jobs SET available_at=clock_timestamp()
            WHERE tenant_id=%s AND job_id=%s""", (tenant, job_id))


def test_local_failure_retries_and_resumes_without_repeating_ocr(dsn):
    async def scenario(pool):
        tenant, jobs, ocr = uuid4(), JobRepository(pool), InlineOCR()
        job_id = await admit(pool, tenant)
        processor = PipelineProcessor(ocr, FailingRules(1), CheckpointRepository(pool))
        worker = Worker(jobs, processor)

        first = Message(tenant, job_id)
        await worker.handle(first)
        assert first.actions == ["ack"]  # durable retry committed before ACK
        status, error, attempts, has_result, delayed = await job_row(pool, tenant, job_id)
        assert (status, error, attempts, has_result, delayed) == (
            "RETRY_PENDING", "LOCAL_STAGE_FAILED", 1, False, True)
        assert await stages(pool, tenant, job_id) == ["TEXT_READY"]
        assert await pending_events(pool, tenant, job_id) == 2  # admission + delayed retry

        # Early duplicate notification: not claimable yet, acknowledged, nothing runs.
        early = Message(tenant, job_id)
        await worker.handle(early)
        assert early.actions == ["ack"] and ocr.calls["extraer_texto"] == 1

        await make_ready(pool, tenant, job_id)
        second = Message(tenant, job_id)
        await worker.handle(second)
        assert second.actions == ["ack"]
        assert ocr.calls["extraer_texto"] == 1  # OCR reused from TEXT_READY
        status, error, attempts, has_result, _ = await job_row(pool, tenant, job_id)
        assert (status, error, attempts, has_result) == ("REVIEW_REQUIRED", None, 2, True)
        assert await stages(pool, tenant, job_id) == ["EXTRACTED", "TEXT_READY"]

    run(dsn, scenario)


def test_crash_after_persisted_extraction_does_not_repeat_inference(dsn):
    async def scenario(pool):
        tenant, jobs, ocr, llm = uuid4(), JobRepository(pool), InlineOCR(), FakeLLM()
        job_id = await admit(pool, tenant)
        processor = PipelineProcessor(ocr, llm, CheckpointRepository(pool))

        job = await jobs.claim(tenant, job_id, checkpointed=True)
        await processor(job)  # worker dies after extraction, before the final commit
        await expire_lease(pool, tenant, job_id)
        assert await jobs.recover_expired() >= 1  # global sweep: other expired jobs may exist
        status, error, *_ = await job_row(pool, tenant, job_id)
        assert (status, error) == ("RETRY_PENDING", "WORKER_LEASE_EXPIRED")
        with pytest.raises(LostLease):
            await jobs.complete(job, "REVIEW_REQUIRED", {})

        await make_ready(pool, tenant, job_id)
        message = Message(tenant, job_id)
        await Worker(jobs, processor).handle(message)
        assert message.actions == ["ack"]
        assert llm.calls == 1 and ocr.calls["extraer_texto"] == 1
        status, error, attempts, has_result, _ = await job_row(pool, tenant, job_id)
        assert (status, attempts, has_result) == ("REVIEW_REQUIRED", 2, True)

    run(dsn, scenario)


def test_intent_without_response_goes_to_review_not_retry(dsn):
    async def scenario(pool):
        tenant, jobs = uuid4(), JobRepository(pool)

        # (a) Worker process dies while the request is in flight.
        sent = asyncio.Event()

        async def hang():
            sent.set()
            await asyncio.Event().wait()

        llm = FakeLLM(hang)
        job_id = await admit(pool, tenant)
        processor = PipelineProcessor(InlineOCR(), llm, CheckpointRepository(pool))
        job = await jobs.claim(tenant, job_id, checkpointed=True)
        task = asyncio.create_task(processor(job))
        await asyncio.wait_for(sent.wait(), 30)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert "LLM_INTENT" in await stages(pool, tenant, job_id)
        await expire_lease(pool, tenant, job_id)
        assert await jobs.recover_expired() >= 1  # global sweep: other expired jobs may exist
        status, error, *_ = await job_row(pool, tenant, job_id)
        assert (status, error) == ("REVIEW_REQUIRED", "LLM_OUTCOME_UNKNOWN")
        assert await pending_events(pool, tenant, job_id) == 1  # only admission; no retry
        assert llm.calls == 1

        # (b) Provider timeout seen by a live worker: ambiguous, also review.
        async def timeout():
            raise TimeoutError()

        llm = FakeLLM(timeout)
        job_id = await admit(pool, tenant)
        message = Message(tenant, job_id)
        await Worker(jobs, PipelineProcessor(InlineOCR(), llm, CheckpointRepository(pool))
                     ).handle(message)
        assert message.actions == ["ack"]
        status, error, *_ = await job_row(pool, tenant, job_id)
        assert (status, error) == ("REVIEW_REQUIRED", "LLM_OUTCOME_UNKNOWN")
        assert llm.calls == 1

    run(dsn, scenario)


def test_previous_intent_blocks_new_call(dsn):
    async def scenario(pool):
        tenant, jobs, llm = uuid4(), JobRepository(pool), FakeLLM()
        job_id = await admit(pool, tenant)
        calls = 0

        async def in_flight():
            nonlocal calls
            calls += 1
            await asyncio.Event().wait()

        first = await jobs.claim(tenant, job_id, checkpointed=True)
        task = asyncio.create_task(DurableStages(JobCheckpoints(pool, first)).factura(
            extractor=llm, mode="texto", input_hash="a" * 64, external=True, compute=in_flight))
        while calls == 0:
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        # Even if an operator forced a retry, the next attempt must not call again.
        async with pool.connection() as conn:
            await conn.execute("""UPDATE processing_jobs SET status='RETRY_PENDING',
                lease_owner=NULL, lease_until=NULL WHERE tenant_id=%s AND job_id=%s""",
                               (tenant, job_id))
        second = await jobs.claim(tenant, job_id, checkpointed=True)
        with pytest.raises(InferenceOutcomeUnknown):
            await DurableStages(JobCheckpoints(pool, second)).factura(
                extractor=llm, mode="texto", input_hash="a" * 64, external=True,
                compute=in_flight)
        assert calls == 1

    run(dsn, scenario)


def test_stale_worker_cannot_write_and_versions_invalidate(dsn):
    async def scenario(pool):
        tenant, jobs = uuid4(), JobRepository(pool)
        job_id = await admit(pool, tenant)
        old = await jobs.claim(tenant, job_id, checkpointed=True)
        await expire_lease(pool, tenant, job_id)
        assert await jobs.recover_expired() >= 1  # global sweep: other expired jobs may exist
        await make_ready(pool, tenant, job_id)
        current = await jobs.claim(tenant, job_id, checkpointed=True)
        assert current.version > old.version

        payload = {"x": "1"}
        with pytest.raises(LostLease):
            await JobCheckpoints(pool, old).put("TEXT_READY", "b" * 64, "b" * 64, "v", payload)
        # Same owner but older version is also fenced.
        with pytest.raises(LostLease):
            await JobCheckpoints(pool, replace(current, version=old.version)).put(
                "TEXT_READY", "b" * 64, "b" * 64, "v", payload)
        assert await JobCheckpoints(pool, current).put(
            "TEXT_READY", "b" * 64, "b" * 64, "v", payload) == payload
        # Another tenant never sees this job's artifacts.
        other = replace(current, tenant_id=uuid4())
        assert await JobCheckpoints(pool, other).get("TEXT_READY", "b" * 64) is None

        # Exact Decimal/date round trip, and a prompt change misses the cache.
        llm = FakeLLM()
        stage = DurableStages(JobCheckpoints(pool, current))
        exact = FacturaExtraida(total=Campo(valor=Decimal("1190000.50"), evidencia="1.190.000,50"))

        async def compute():
            llm.calls += 1
            return exact
        for _ in range(2):
            got = await stage.factura(extractor=llm, mode="texto", input_hash="c" * 64,
                                      external=True, compute=compute)
            assert got.total.valor == Decimal("1190000.50")
        assert llm.calls == 1
        await stage.factura(extractor=FakeLLM(prompt_version="p2"), mode="texto",
                            input_hash="c" * 64, external=True, compute=compute)
        await stage.factura(extractor=llm, mode="texto", input_hash="d" * 64,
                            external=True, compute=compute)
        assert llm.calls == 3

    run(dsn, scenario)


def test_attempt_budget_and_legacy_claims(dsn):
    async def scenario(pool):
        tenant, jobs, ocr = uuid4(), JobRepository(pool), InlineOCR()
        job_id = await admit(pool, tenant)
        worker = Worker(jobs, PipelineProcessor(ocr, FailingRules(99), CheckpointRepository(pool)))
        for expected in ("RETRY_PENDING", "RETRY_PENDING", "REVIEW_REQUIRED"):
            await make_ready(pool, tenant, job_id)
            await worker.handle(Message(tenant, job_id))
            assert (await job_row(pool, tenant, job_id))[0] == expected
        status, error, attempts, *_ = await job_row(pool, tenant, job_id)
        assert (error, attempts) == ("ATTEMPTS_EXHAUSTED", 3)
        assert ocr.calls["extraer_texto"] == 1

        # A claim without the intent protocol (pre-PR-05 worker) stays conservative.
        legacy = await admit(pool, tenant)
        await jobs.claim(tenant, legacy)
        await expire_lease(pool, tenant, legacy)
        assert await jobs.recover_expired() >= 1  # global sweep: other expired jobs may exist
        status, error, *_ = await job_row(pool, tenant, legacy)
        assert (status, error) == ("REVIEW_REQUIRED", "WORKER_LEASE_EXPIRED")

    run(dsn, scenario)
