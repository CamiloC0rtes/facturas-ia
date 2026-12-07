"""PR-07b gates: admission backpressure, readiness, reconciliation spacing,
database timeouts and shutdown grace. Real PostgreSQL where needed."""
import asyncio
import os
from uuid import uuid4

import pytest

from facturas.admission import AdmissionLimits, AdmissionRepository, Backpressure
from facturas.db import connection_kwargs, migrate
from facturas.jobs import JobRepository
from facturas.worker import run_until_stopped
from test_checkpoints import dsn, run  # noqa: F401

TOKEN = "integration-only-" + "y" * 32
HUGE = 10 ** 9


async def active_jobs(pool):
    async with pool.connection() as conn:
        cur = await conn.execute("""SELECT count(*) FROM processing_jobs
            WHERE status IN ('PENDING','PROCESSING','RETRY_PENDING')""")
        return (await cur.fetchone())[0]


async def jobs_of(pool, tenant):
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT count(*) FROM processing_jobs WHERE tenant_id=%s",
                                 (tenant,))
        return (await cur.fetchone())[0]


def test_admission_quotas_refuse_before_storing_and_keep_idempotent_replay(dsn):
    async def scenario(pool):
        tenant = uuid4()
        repo = AdmissionRepository(pool, AdmissionLimits(2, HUGE, HUGE, HUGE))
        first = await repo.admit(tenant, "a", "f.pdf", "pdf", b"one")
        await repo.admit(tenant, "b", "f.pdf", "pdf", b"two")
        with pytest.raises(Backpressure) as refused:
            await repo.admit(tenant, "c", "f.pdf", "pdf", b"three")
        assert (refused.value.status_code, refused.value.retry_after) == (429, 30)
        assert await jobs_of(pool, tenant) == 2  # nothing stored
        replay = await repo.admit(tenant, "a", "f.pdf", "pdf", b"one")  # saturated, still OK
        assert (replay.job_id, replay.replayed) == (first.job_id, True)
        other = uuid4()  # another tenant is not affected by this tenant's quota
        await repo.admit(other, "a", "f.pdf", "pdf", b"one")

        tenant = uuid4()
        repo = AdmissionRepository(pool, AdmissionLimits(HUGE, 10, HUGE, HUGE))
        await repo.admit(tenant, "a", "f.pdf", "pdf", b"12345678")
        with pytest.raises(Backpressure) as refused:
            await repo.admit(tenant, "b", "f.pdf", "pdf", b"123")
        assert refused.value.status_code == 429

        current = await active_jobs(pool)
        repo = AdmissionRepository(pool, AdmissionLimits(HUGE, HUGE, current + 1, HUGE))
        await repo.admit(uuid4(), "a", "f.pdf", "pdf", b"x")
        with pytest.raises(Backpressure) as refused:
            await repo.admit(uuid4(), "a", "f.pdf", "pdf", b"x")
        assert (refused.value.status_code, refused.value.retry_after) == (503, 10)

        tenant = uuid4()
        old = await AdmissionRepository(pool).admit(tenant, "old", "f.pdf", "pdf", b"x")
        async with pool.connection() as conn:
            await conn.execute("""UPDATE processing_jobs SET created_at=clock_timestamp()
                - interval '2 hours' WHERE tenant_id=%s AND job_id=%s""", (tenant, old.job_id))
        try:
            repo = AdmissionRepository(pool, AdmissionLimits(HUGE, HUGE, HUGE, 3600))
            with pytest.raises(Backpressure) as refused:
                await repo.admit(uuid4(), "a", "f.pdf", "pdf", b"x")
            assert refused.value.reason == "processing is falling behind"
        finally:  # do not leave an old PENDING job for other tests
            async with pool.connection() as conn:
                await conn.execute("""UPDATE processing_jobs SET status='FAILED'
                    WHERE tenant_id=%s""", (tenant,))

    run(dsn, scenario)


def test_api_maps_backpressure_and_readiness(dsn, monkeypatch):
    from fastapi.testclient import TestClient
    asyncio.run(migrate(dsn))
    monkeypatch.setenv("FACTURAS_DATABASE_URL", dsn)
    monkeypatch.setenv("FACTURAS_DURABLE_TENANT", str(uuid4()))
    monkeypatch.setenv("FACTURAS_DURABLE_TOKEN", TOKEN)
    monkeypatch.setenv("FACTURAS_MAX_TENANT_BACKLOG", "1")
    monkeypatch.setenv("FACTURAS_MAX_GLOBAL_BACKLOG", str(HUGE))
    monkeypatch.setenv("FACTURAS_MAX_BACKLOG_AGE_SECONDS", str(HUGE))
    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "FACTURAS_LLM"):
        monkeypatch.delenv(key, raising=False)
    from facturas.api import app
    auth = {"Authorization": f"Bearer {TOKEN}"}
    files = {"archivo": ("f.pdf", b"%PDF-fixture")}
    with TestClient(app) as client:
        assert client.get("/ready").json() == {"ready": True, "durable": True}
        first = client.post("/v2/facturas", headers={**auth, "Idempotency-Key": "1"}, files=files)
        assert first.status_code == 202
        refused = client.post("/v2/facturas", headers={**auth, "Idempotency-Key": "2"},
                              files={"archivo": ("f.pdf", b"%PDF-other")})
        assert refused.status_code == 429 and refused.headers["Retry-After"] == "30"
        again = client.post("/v2/facturas", headers={**auth, "Idempotency-Key": "1"}, files=files)
        assert again.status_code == 202 and again.json()["replayed"] is True
    monkeypatch.setenv("FACTURAS_MAX_GLOBAL_BACKLOG", "1")
    with TestClient(app) as client:
        ready = client.get("/ready")
        assert ready.status_code == 503 and ready.json()["reason"] == "saturated"
        assert client.get("/health").status_code == 200  # liveness is independent
    monkeypatch.delenv("FACTURAS_DATABASE_URL")
    with TestClient(app) as client:
        assert client.get("/ready").json() == {"ready": True, "durable": False}


def test_renotification_backs_off_with_each_notification(dsn):
    async def scenario(pool):
        tenant = uuid4()
        job = await AdmissionRepository(pool).admit(tenant, "k", "f.pdf", "pdf", b"x")
        jobs = JobRepository(pool)

        async def set_events(count, last_published_seconds_ago):
            async with pool.connection() as conn:
                await conn.execute("DELETE FROM outbox_events WHERE tenant_id=%s", (tenant,))
                await conn.execute("""UPDATE processing_jobs SET created_at=clock_timestamp()
                    - interval '1 day' WHERE tenant_id=%s""", (tenant,))
                for i in range(count):
                    await conn.execute("""
                        INSERT INTO outbox_events(tenant_id, event_id, job_id, event_type,
                                                  published_at)
                        VALUES (%s,%s,%s,'job.accepted',
                                clock_timestamp() - (%s + %s) * interval '1 second')
                    """, (tenant, uuid4(), job.job_id, last_published_seconds_ago, 1000 * i))

        async def renotified():
            # Scope the sweep to this tenant's job by checking its new event.
            await jobs.reconcile_pending(limit=10000, grace_seconds=120)
            async with pool.connection() as conn:
                cur = await conn.execute("""SELECT count(*) FROM outbox_events
                    WHERE tenant_id=%s AND published_at IS NULL""", (tenant,))
                return (await cur.fetchone())[0] == 1

        await set_events(1, 200)        # 1 notification: quiet period 120 s
        assert await renotified()
        await set_events(3, 300)        # 3 notifications: 480 s
        assert not await renotified()
        await set_events(3, 600)
        assert await renotified()
        await set_events(12, 3000)      # capped at 3600 s
        assert not await renotified()
        await set_events(12, 3700)
        assert await renotified()
        async with pool.connection() as conn:
            await conn.execute("UPDATE processing_jobs SET status='FAILED' WHERE tenant_id=%s",
                               (tenant,))

    run(dsn, scenario)


def test_database_timeouts_are_applied(dsn, monkeypatch):
    monkeypatch.setenv("FACTURAS_DB_LOCK_TIMEOUT_MS", "200")
    kwargs = connection_kwargs()
    assert "-c statement_timeout=15000" in kwargs["options"]
    monkeypatch.setenv("FACTURAS_DB_STATEMENT_TIMEOUT_MS", "0")
    with pytest.raises(ValueError):
        connection_kwargs()

    async def scenario():
        import psycopg
        from psycopg_pool import AsyncConnectionPool
        await migrate(dsn)
        tenant = uuid4()
        async with AsyncConnectionPool(dsn, min_size=1, max_size=2, kwargs=kwargs,
                                       open=False) as pool:
            await pool.wait()
            job = await AdmissionRepository(pool).admit(tenant, "k", "f.pdf", "pdf", b"x")
            async with pool.connection() as conn:
                cur = await conn.execute("SHOW lock_timeout")
                assert (await cur.fetchone())[0] == "200ms"
            async with pool.connection() as holder:
                async with holder.transaction():
                    await holder.execute("""SELECT 1 FROM processing_jobs
                        WHERE tenant_id=%s FOR UPDATE""", (tenant,))
                    with pytest.raises(psycopg.errors.LockNotAvailable):
                        async with pool.connection() as waiter:
                            await waiter.execute("""UPDATE processing_jobs SET attempts=1
                                WHERE tenant_id=%s AND job_id=%s""", (tenant, job.job_id))
            async with pool.connection() as conn:
                await conn.execute("UPDATE processing_jobs SET status='FAILED' WHERE tenant_id=%s",
                                   (tenant,))
    asyncio.run(scenario())


def test_shutdown_grace():
    async def scenario():
        # Work that finishes on its own.
        async def quick():
            return None
        await run_until_stopped(quick(), asyncio.Event(), 1)

        # Stop requested; active work drains within the grace period.
        stop, drained = asyncio.Event(), asyncio.Event()

        async def drains():
            await stop.wait()
            await asyncio.sleep(0.05)
            drained.set()
        stop_later = asyncio.get_running_loop().call_later(0.01, stop.set)
        await run_until_stopped(drains(), stop, 1)
        assert drained.is_set()
        stop_later.cancel()

        # Work exceeding the grace period is cancelled.
        stop, cancelled = asyncio.Event(), asyncio.Event()

        async def stuck():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        stop.set()
        await asyncio.wait_for(run_until_stopped(stuck(), stop, 0.1), 2)
        assert cancelled.is_set()

        # Failures are not swallowed.
        async def boom():
            raise RuntimeError("consumer crashed")
        with pytest.raises(RuntimeError):
            await run_until_stopped(boom(), asyncio.Event(), 1)

    asyncio.run(scenario())
