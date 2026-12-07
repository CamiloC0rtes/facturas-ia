"""PR-07b: audited, database-driven DLQ replay. Real PostgreSQL and RabbitMQ."""
import asyncio
import json
import os
from uuid import uuid4

import pytest

from facturas.admission import AdmissionRepository
from facturas.db import migrate
from facturas.dlq import replay_dead_letters
from facturas.jobs import JobRepository


def notification(tenant, job_id):
    return json.dumps({"event_id": str(uuid4()), "tenant_id": str(tenant),
                       "job_id": str(job_id), "event_type": "job.accepted",
                       "schema_version": 1}).encode()


def test_dlq_replay_is_audited_and_driven_by_job_state():
    dsn = os.getenv("FACTURAS_TEST_DELIVERY_DATABASE_URL")
    amqp = os.getenv("FACTURAS_TEST_AMQP_URL")
    if not dsn or not amqp:
        pytest.skip("requires isolated PostgreSQL and RabbitMQ services")

    async def scenario():
        import aio_pika
        from psycopg_pool import AsyncConnectionPool
        from facturas.broker import DEAD_EXCHANGE, DEAD_QUEUE, ROUTING_KEY, topology
        await migrate(dsn)
        async with AsyncConnectionPool(dsn, min_size=1, max_size=4, open=False) as pool:
            await pool.wait()
            connection = await aio_pika.connect_robust(amqp, timeout=10)
            async with connection:
                channel = await connection.channel(publisher_confirms=True)
                await topology(channel)
                dead = await channel.declare_queue(DEAD_QUEUE, passive=True)
                await dead.purge()
                exchange = await channel.get_exchange(DEAD_EXCHANGE)
                admission, jobs, tenant = AdmissionRepository(pool), JobRepository(pool), uuid4()
                waiting = await admission.admit(tenant, "w", "f.pdf", "pdf", b"w")
                terminal = await admission.admit(tenant, "t", "f.pdf", "pdf", b"t")
                busy = await admission.admit(tenant, "b", "f.pdf", "pdf", b"b")
                async with pool.connection() as conn:
                    await conn.execute("""UPDATE processing_jobs SET status='REVIEW_REQUIRED'
                        WHERE tenant_id=%s AND job_id=%s""", (tenant, terminal.job_id))
                    # The admission event was already published: only a replay can renotify.
                    await conn.execute("""UPDATE outbox_events SET published_at=clock_timestamp()
                        WHERE tenant_id=%s""", (tenant,))
                assert await jobs.claim(tenant, busy.job_id) is not None
                bodies = [notification(tenant, waiting.job_id),
                          notification(tenant, terminal.job_id),
                          notification(tenant, busy.job_id),
                          notification(tenant, uuid4()),
                          b"not json"]
                for body in bodies:
                    await exchange.publish(aio_pika.Message(body, message_id=str(uuid4())),
                                           routing_key=ROUTING_KEY)

                with pytest.raises(ValueError):
                    await replay_dead_letters(pool, dead, actor=" ", reason="x")
                outcomes = await replay_dead_letters(pool, dead, actor="ops@example",
                                                     reason="relay outage drill")
                assert dict(outcomes) == {"REQUEUED_VIA_OUTBOX": 1, "DISCARDED_TERMINAL": 1,
                                          "DISCARDED_IN_PROGRESS": 1,
                                          "DISCARDED_UNKNOWN_JOB": 1, "STOPPED_ON_INVALID": 1}
                async with pool.connection() as conn:
                    cur = await conn.execute("""SELECT count(*) FROM outbox_events
                        WHERE tenant_id=%s AND job_id=%s AND published_at IS NULL""",
                                             (tenant, waiting.job_id))
                    assert (await cur.fetchone())[0] == 1
                # The invalid message stays until an explicit decision.
                again = await replay_dead_letters(pool, dead, actor="ops", reason="second pass",
                                                  discard_invalid=True)
                assert dict(again) == {"DISCARDED_INVALID": 1}
                assert await dead.get(fail=False) is None
                async with pool.connection() as conn:
                    cur = await conn.execute("""SELECT outcome, actor FROM dlq_replays
                        WHERE tenant_id=%s OR (tenant_id IS NULL AND actor='ops')
                        ORDER BY created_at""", (tenant,))
                    rows = await cur.fetchall()
                assert [r[0] for r in rows][-1] == "DISCARDED_INVALID"
                assert len([r for r in rows if r[1] == "ops@example"]) == 4
                # Leave the shared delivery database as other tests expect it.
                async with pool.connection() as conn:
                    await conn.execute("""UPDATE outbox_events SET published_at=clock_timestamp()
                        WHERE tenant_id=%s AND published_at IS NULL""", (tenant,))
                    await conn.execute("""UPDATE processing_jobs SET status='FAILED',
                        lease_owner=NULL, lease_until=NULL WHERE tenant_id=%s""", (tenant,))

    asyncio.run(scenario())
