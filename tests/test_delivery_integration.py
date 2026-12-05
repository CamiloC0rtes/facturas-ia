"""Run only against dedicated disposable PostgreSQL and RabbitMQ services."""
import asyncio
import os
from uuid import uuid4

import pytest

from facturas.admission import AdmissionRepository
from facturas.db import migrate
from facturas.jobs import JobRepository, LostLease
from facturas.outbox import OutboxRepository
from facturas.worker import PipelineProcessor, Worker
from facturas.relay import Relay
from facturas.ocr_pool import OCRPool


def test_real_delivery_and_recovery():
    dsn = os.getenv("FACTURAS_TEST_DELIVERY_DATABASE_URL")
    amqp = os.getenv("FACTURAS_TEST_AMQP_URL")
    if not dsn or not amqp:
        pytest.skip("requires isolated PostgreSQL and RabbitMQ services")

    async def scenario():
        import aio_pika
        from psycopg_pool import AsyncConnectionPool
        from facturas.broker import ConfirmedPublisher, topology, DEAD_QUEUE
        from test_v04_xml import attached_con_respuesta

        await migrate(dsn)
        async with AsyncConnectionPool(dsn, min_size=1, max_size=6, open=False) as pool:
            await pool.wait()
            connection = await aio_pika.connect_robust(amqp, timeout=10)
            async with connection:
                channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
                exchange, queue = await topology(channel)
                publisher = ConfirmedPublisher(exchange)
                admission = AdmissionRepository(pool)
                outbox = OutboxRepository(pool)
                jobs = JobRepository(pool)
                tenant = uuid4()
                first = await admission.admit(tenant, "one", "f.xml", "xml", attached_con_respuesta())
                # Simulate publisher death AFTER broker ACK, BEFORE DB published_at.
                event, = await outbox.claim()
                assert event.job_id == first.job_id
                await publisher.publish(event)
                async with pool.connection() as conn:
                    await conn.execute(
                        "UPDATE outbox_events SET claim_until=clock_timestamp()-interval '1 second' WHERE tenant_id=%s AND event_id=%s",
                        (tenant, event.event_id))
                second_claim, = await outbox.claim()
                assert second_claim.event_id == event.event_id
                assert second_claim.claim_token != event.claim_token
                assert not await outbox.published(event)
                await publisher.publish(second_claim)
                assert await outbox.published(second_claim)
                ocr = OCRPool(1, 1)
                calls = 0
                try:
                    processor = PipelineProcessor(ocr)
                    async def counted(job):
                        nonlocal calls
                        calls += 1
                        return await processor(job)
                    worker = Worker(jobs, counted)
                    for _ in range(2):
                        message = await queue.get(timeout=10)
                        await worker.handle(message)
                        assert message.processed
                    assert calls == 1
                    result = await admission.result(tenant, first.job_id)
                    assert result["status"] == "REVIEW_REQUIRED"
                    assert result["result"]["fuente"] == "xml_dian"
                    assert result["result"]["decision"] == "revision"
                    assert result["result"]["cobro"] is None
                    assert "texto" not in result["result"]
                    assert await admission.result(uuid4(), first.job_id) is None
                    async with pool.connection() as conn:
                        cur = await conn.execute("SELECT count(*) FROM charge_drafts WHERE tenant_id=%s", (tenant,))
                        assert (await cur.fetchone())[0] == 0
                    # Lost worker lease: only one claim, stale heartbeat and commit rejected.
                    abandoned = await admission.admit(tenant, "two", "f.xml", "xml", attached_con_respuesta())
                    claims = await asyncio.gather(*(jobs.claim(tenant, abandoned.job_id) for _ in range(8)))
                    assert sum(c is not None for c in claims) == 1
                    job = next(c for c in claims if c is not None)
                    assert await jobs.heartbeat(job)
                    async with pool.connection() as conn:
                        await conn.execute("UPDATE processing_jobs SET lease_until=clock_timestamp()-interval '1 second' WHERE tenant_id=%s AND job_id=%s", (tenant, job.job_id))
                    assert await jobs.recover_expired() == 1
                    assert not await jobs.heartbeat(job)
                    with pytest.raises(LostLease):
                        await jobs.complete(job, "COMPLETED", {})
                    assert await jobs.disposition(tenant, job.job_id) == "REVIEW_REQUIRED"
                    # The original notification for this already-terminal job is harmless.
                    assert await Relay(outbox, publisher).once()
                    await worker.handle(await queue.get(timeout=10))
                    assert calls == 1
                    # Simulate a lost notification by confirming its event without publishing.
                    pending = await admission.admit(tenant, "three", "f.xml", "xml", attached_con_respuesta())
                    lost, = await outbox.claim()
                    assert lost.job_id == pending.job_id
                    assert await outbox.published(lost)
                    async with pool.connection() as conn:
                        await conn.execute("UPDATE processing_jobs SET created_at=clock_timestamp()-interval '10 minutes' WHERE tenant_id=%s AND job_id=%s", (tenant, pending.job_id))
                        await conn.execute("UPDATE outbox_events SET published_at=clock_timestamp()-interval '10 minutes' WHERE tenant_id=%s AND event_id=%s", (tenant, lost.event_id))
                    assert await jobs.reconcile_pending() == 1
                    assert await jobs.reconcile_pending() == 0
                    # Failure to publish leaves event pending with backoff.
                    class BrokenPublisher:
                        async def publish(self, event):
                            raise OSError("simulated outage")
                    assert await Relay(outbox, BrokenPublisher()).once()
                    async with pool.connection() as conn:
                        cur = await conn.execute("SELECT published_at, claim_token, available_at > clock_timestamp() FROM outbox_events WHERE tenant_id=%s AND job_id=%s AND published_at IS NULL", (tenant, pending.job_id))
                        assert await cur.fetchone() == (None, None, True)
                        await conn.execute("UPDATE outbox_events SET available_at=clock_timestamp() WHERE tenant_id=%s AND job_id=%s AND published_at IS NULL", (tenant, pending.job_id))
                    assert await Relay(outbox, publisher).once()
                    await worker.handle(await queue.get(timeout=10))
                    assert calls == 2
                    assert await jobs.disposition(tenant, pending.job_id) == "REVIEW_REQUIRED"
                    # Actual invalid notification is rejected and routed to DLQ.
                    await exchange.publish(aio_pika.Message(b"invalid"), routing_key="job.ready", mandatory=True)
                    await worker.handle(await queue.get(timeout=10))
                    dead = await channel.get_queue(DEAD_QUEUE)
                    # basic_get returns immediately when empty; dead-letter routing is asynchronous.
                    # Wait for actual delivery with a bounded consumer deadline.
                    async with dead.iterator() as iterator:
                        dead_message = await asyncio.wait_for(anext(iterator), timeout=10)
                        assert dead_message.body == b"invalid"
                        await dead_message.ack()
                finally:
                    await ocr.aclose()

    asyncio.run(scenario())
