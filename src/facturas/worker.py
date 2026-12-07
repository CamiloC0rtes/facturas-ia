"""Single-delivery worker; scale replicas only within global resource budgets."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from uuid import UUID

from .jobs import JobRepository, LostLease, TERMINAL

logger = logging.getLogger(__name__)


def decode_message(body: bytes):
    if len(body) > 4096:
        raise ValueError("oversized notification")
    data = json.loads(body)
    if not isinstance(data, dict) or data.get("schema_version") != 1 or data.get("event_type") != "job.accepted":
        raise ValueError("unsupported notification")
    UUID(data["event_id"])
    return UUID(data["tenant_id"]), UUID(data["job_id"])


class Worker:
    def __init__(self, repository, processor, *, lease_seconds=90, heartbeat_seconds=20,
                 deadline_seconds=180, finalizer=None):
        if not 0 < heartbeat_seconds < lease_seconds / 2 or deadline_seconds <= 0:
            raise ValueError("invalid worker timing")
        self.repository = repository
        self.processor = processor
        self.lease_seconds = lease_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.deadline_seconds = deadline_seconds
        # Only processors that persist intent before external calls are retryable.
        self.checkpointed = bool(getattr(processor, "durable_checkpoints", False))
        # finalization.Finalizer: verified identity, unique draft and terminal
        # status in one fenced transaction. None keeps the PR-04 review gate.
        self.finalizer = finalizer

    async def _heartbeat(self, job):
        while True:
            await asyncio.sleep(self.heartbeat_seconds)
            if not await self.repository.heartbeat(job, self.lease_seconds):
                raise LostLease()

    async def _process(self, job):
        processing = asyncio.create_task(self.processor(job))
        heartbeat = asyncio.create_task(self._heartbeat(job))
        try:
            async with asyncio.timeout(self.deadline_seconds):
                done, _ = await asyncio.wait((processing, heartbeat),
                                             return_when=asyncio.FIRST_COMPLETED)
                if heartbeat in done:
                    # Prioritize lost ownership or DB uncertainty over completion.
                    heartbeat.result()
                    raise LostLease()
                return processing.result()
        finally:
            for task in (processing, heartbeat):
                if not task.done():
                    task.cancel()
            await asyncio.gather(processing, heartbeat, return_exceptions=True)

    async def _commit_result(self, job, result):
        if self.finalizer is not None:
            await self.finalizer.finalize(job, result)
            return
        # Without a finalizer, never expose an automatic draft in the durable path:
        # fiscal identity and currency are not independently verified.
        from .models import Decision, Hallazgo, Severidad
        if result.decision == Decision.AUTOMATICO:
            result.decision = Decision.REVISION
            result.cobro = None
            result.hallazgos.append(Hallazgo(
                regla="identidad_fiscal_pendiente", severidad=Severidad.ERROR,
                mensaje="Identidad fiscal y moneda requieren verificacion independiente"))
        status = "FAILED" if result.decision == Decision.RECHAZADO else "REVIEW_REQUIRED"
        await self.repository.complete(job, status,
                                       result.model_dump(mode="json", exclude={"texto"}))

    async def handle(self, message):
        try:
            tenant, job_id = decode_message(message.body)
        except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
            await message.reject(requeue=False)
            return
        try:
            job = await self.repository.claim(tenant, job_id, lease_seconds=self.lease_seconds,
                                              checkpointed=self.checkpointed)
            if job is None:
                status = await self.repository.disposition(tenant, job_id)
                if status is None:
                    await message.reject(requeue=False)
                else:
                    # Terminal or recoverable by the mandatory DB reconciler:
                    # pending/delayed jobs are renotified; expired owners reviewed.
                    await message.ack()
                return
            try:
                result = await self._process(job)
            except LostLease:
                # No stale commit. Reconciler resolves the durable job.
                await message.reject(requeue=False)
                return
            except Exception as exc:
                if self.checkpointed:
                    # Intent markers are durable before every external call, so the
                    # database decides: retry with backoff only if nothing is
                    # unanswered and budget remains; otherwise review.
                    from .provider_guard import Deferred
                    if isinstance(exc, Deferred):
                        # Nothing was sent: wait as told, attempt given back.
                        status = await self.repository.release_after_failure(
                            job, exc.error_code, retry_after=exc.retry_after,
                            refund_attempt=exc.refund_attempt)
                    else:
                        status = await self.repository.release_after_failure(
                            job, "LOCAL_STAGE_FAILED")
                    logger.warning("job attempt failed (%s): %s", type(exc).__name__, status)
                else:
                    logger.warning("job processing uncertain: %s", type(exc).__name__)
                    await self.repository.complete(job, "REVIEW_REQUIRED", None,
                                                   "PROCESSING_UNCERTAIN")
            else:
                await self._commit_result(job, result)
            # All processing paths commit (terminal or delayed retry) before acknowledging.
            await message.ack()
        except asyncio.CancelledError:
            # Channel close redelivers unacknowledged messages; lease remains durable.
            raise
        except Exception as exc:
            logger.warning("delivery failed: %s", type(exc).__name__)
            if not message.processed:
                # Avoid hot requeue loops. PostgreSQL is source of recovery.
                await message.reject(requeue=False)


class PipelineProcessor:
    def __init__(self, ocr, extractor=None, checkpoints=None, ledger=None):
        self.ocr = ocr
        self.extractor = extractor
        # CheckpointRepository: resume from persisted stages and record intent
        # before external inference. None keeps the PR-04 behaviour.
        self.checkpoints = checkpoints
        self.durable_checkpoints = checkpoints is not None
        # InferenceLedger (PR-06): reuse, attempts, usage and cost per inference.
        if ledger is not None and checkpoints is None:
            raise ValueError("the inference ledger requires durable checkpoints")
        self.ledger = ledger

    async def __call__(self, job):
        from .extractores import ExtractorReglas
        from .pipeline import Pipeline
        from .pipeline_async import AsyncPipeline

        stages = None
        if self.checkpoints is not None:
            from .checkpoints import DurableStages
            stages = DurableStages(self.checkpoints.for_job(job), self.ledger)
        # One fresh pipeline per job: no process-local cross-tenant dedup state.
        pipe = AsyncPipeline(Pipeline(extractor=self.extractor or ExtractorReglas(),
                                      segundo=ExtractorReglas() if self.extractor else None),
                             self.ocr, llm_concurrency=1, stages=stages)
        if job.media_type == "zip":
            return await pipe.procesar_zip(job.payload, job.filename)
        if job.media_type == "xml":
            return await pipe.procesar(None, job.filename, xml=job.payload)
        if job.media_type == "pdf":
            return await pipe.procesar(job.payload, job.filename)
        raise ValueError("unsupported stored media type")


async def reconcile(repository, stop):
    while not stop.is_set():
        try:
            await repository.recover_expired()
            await repository.reconcile_pending()
        except Exception as exc:
            logger.warning("job reconciliation failed: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=5)
        except TimeoutError:
            pass


async def consume(queue, worker, stop):
    # A single delivery at a time; prefetch=1. Stop intake before draining.
    async with queue.iterator() as iterator:
        while not stop.is_set():
            next_message = asyncio.create_task(anext(iterator))
            stopping = asyncio.create_task(stop.wait())
            try:
                done, _ = await asyncio.wait((next_message, stopping),
                                             return_when=asyncio.FIRST_COMPLETED)
                if stopping in done:
                    if next_message.done() and not next_message.cancelled():
                        message = next_message.result()
                        await message.reject(requeue=True)
                    break
                message = next_message.result()
            finally:
                for task in (next_message, stopping):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(next_message, stopping, return_exceptions=True)
            await worker.handle(message)


async def run_until_stopped(work, stop: asyncio.Event, grace: float):
    """Run `work` until it ends; after `stop`, allow `grace` seconds to drain.

    A message still being processed after the grace period is cancelled: it
    stays unacknowledged (redelivered when the channel closes), its lease
    expires and the reconciler resolves it with the checkpoint/ledger policy
    (a request possibly sent to a provider becomes UNKNOWN, never retried
    blindly). Native OCR already running in the pool cannot be interrupted;
    the pool shutdown waits for it.
    """
    task = asyncio.ensure_future(work)
    stopping = asyncio.ensure_future(stop.wait())
    try:
        await asyncio.wait({task, stopping}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done():
            done, _ = await asyncio.wait({task}, timeout=grace)
            if not done:
                logger.warning("shutdown grace (%ss) exceeded: cancelling active work", grace)
                task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if not task.cancelled() and task.exception() is not None:
            raise task.exception()
    finally:
        stopping.cancel()
        await asyncio.gather(stopping, return_exceptions=True)


async def main():
    import aio_pika
    from psycopg_pool import AsyncConnectionPool
    from .broker import topology
    from .checkpoints import CheckpointRepository
    from .finalization import Finalizer
    from .ledger import InferenceLedger, PriceTable
    from .provider_guard import ProviderGuard
    from .fiscal import verifier_from_env
    from .ocr_pool import OCRPool
    from .runtime import shutdown_event
    from .extractores_async import extractor_llm_async

    stop = shutdown_event()
    grace = float(os.getenv("FACTURAS_SHUTDOWN_GRACE_SECONDS", "30"))
    if grace <= 0:
        raise ValueError("FACTURAS_SHUTDOWN_GRACE_SECONDS must be positive")
    # Fiscal verification policy fails fast on unknown values. Default: none,
    # so every automatic decision still goes to review.
    verifier = verifier_from_env()
    logger.info("fiscal verifier: %s", verifier.name)
    # No paid provider by default. Explicit opt-in only; no blind retries.
    llm_provider = os.getenv("FACTURAS_WORKER_LLM")
    llm = extractor_llm_async(llm_provider) if llm_provider else None
    ocr = None
    try:
        ocr = OCRPool(int(os.getenv("FACTURAS_OCR_WORKERS", "2")),
                      int(os.getenv("FACTURAS_OCR_THREADS", "1")))
        from .db import connection_kwargs
        async with AsyncConnectionPool(os.environ["FACTURAS_DATABASE_URL"],
                                       min_size=1, max_size=4, timeout=5,
                                       kwargs=connection_kwargs(), open=False) as pool:
            await pool.wait(timeout=10)
            repository = JobRepository(pool)
            connection = await aio_pika.connect_robust(os.environ["FACTURAS_AMQP_URL"], timeout=10)
            async with connection:
                channel = await connection.channel()
                await channel.set_qos(prefetch_count=1)
                _, queue = await topology(channel)
                recovery = asyncio.create_task(reconcile(repository, stop))
                try:
                    ledger = InferenceLedger(pool, PriceTable.from_env(), guard=ProviderGuard())
                    processor = PipelineProcessor(ocr, llm, CheckpointRepository(pool), ledger)
                    finalizer = Finalizer(pool, verifier)
                    await run_until_stopped(
                        consume(queue, Worker(repository, processor, finalizer=finalizer), stop),
                        stop, grace)
                finally:
                    stop.set()
                    await recovery
    finally:
        try:
            if ocr is not None:
                await ocr.aclose()
        finally:
            if llm is not None:
                await llm.aclose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
