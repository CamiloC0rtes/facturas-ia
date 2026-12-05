"""Integration tests against an explicitly designated disposable PostgreSQL DB."""
import asyncio
import os
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from facturas.admission import AdmissionRepository, IdempotencyConflict
from facturas.db import migrate
from facturas.invoice_repository import (
    DraftConflict, DraftData, FiscalIdentity, IdentityConflict, InvoiceRepository,
)


@pytest.fixture
def dsn():
    value = os.getenv("FACTURAS_TEST_DATABASE_URL")
    if not value:
        pytest.skip("requires disposable PostgreSQL database")
    return value


async def with_db(dsn, scenario):
    from psycopg_pool import AsyncConnectionPool

    await migrate(dsn)
    await migrate(dsn)  # repeated application must be harmless
    async with AsyncConnectionPool(dsn, min_size=1, max_size=8, open=False) as pool:
        await pool.wait()
        await scenario(pool)


async def count(pool, tenant, table):
    # Only fixed internal table names are accepted.
    assert table in {"uploads", "processing_jobs", "request_idempotency",
                     "outbox_events", "invoices", "charge_drafts", "job_invoices"}
    async with pool.connection() as conn:
        cur = await conn.execute(f"SELECT count(*) FROM {table} WHERE tenant_id=%s", (tenant,))
        return (await cur.fetchone())[0]


def test_concurrent_admission(dsn):
    async def scenario(pool):
        tenant, other = uuid4(), uuid4()
        repo = AdmissionRepository(pool)
        results = await asyncio.gather(*(
            repo.admit(tenant, "same", f"{i}.pdf", "pdf", b"fixture")
            for i in range(24)
        ))
        assert len({r.job_id for r in results}) == 1
        assert sum(not r.replayed for r in results) == 1
        for table in ("uploads", "processing_jobs", "request_idempotency", "outbox_events"):
            assert await count(pool, tenant, table) == 1
        with pytest.raises(IdempotencyConflict):
            await repo.admit(tenant, "same", "a.pdf", "pdf", b"different")
        with pytest.raises(IdempotencyConflict):
            await repo.admit(tenant, "same", "a.xml", "xml", b"fixture")
        assert await repo.status(other, results[0].job_id) is None
        independent = await repo.admit(other, "same", "a.pdf", "pdf", b"fixture")
        assert independent.job_id != results[0].job_id
        assert (await repo.status(tenant, results[0].job_id))["status"] == "PENDING"

    asyncio.run(with_db(dsn, scenario))


def test_admission_transaction_rollback(dsn):
    async def scenario(pool):
        import psycopg
        tenant = uuid4()
        repo = AdmissionRepository(pool)
        # Inject a tenant-specific database failure on the final write.
        # This exercises rollback of uploads, jobs AND idempotency after all three
        # inserts have already succeeded inside the transaction.
        from psycopg import sql
        constraint = "test_outbox_failure_" + tenant.hex
        async with pool.connection() as conn:
            await conn.execute(sql.SQL(
                "ALTER TABLE outbox_events ADD CONSTRAINT {} CHECK (tenant_id <> {}::uuid)"
            ).format(sql.Identifier(constraint), sql.Literal(str(tenant))))
        try:
            with pytest.raises(psycopg.errors.CheckViolation):
                await repo.admit(tenant, "retry", "good.pdf", "pdf", b"fixture")
            for table in ("uploads", "processing_jobs", "request_idempotency", "outbox_events"):
                assert await count(pool, tenant, table) == 0
        finally:
            async with pool.connection() as conn:
                await conn.execute(sql.SQL("ALTER TABLE outbox_events DROP CONSTRAINT {}")
                                   .format(sql.Identifier(constraint)))
        for table in ("uploads", "processing_jobs", "request_idempotency", "outbox_events"):
            assert await count(pool, tenant, table) == 0
        retry = await repo.admit(tenant, "retry", "good.pdf", "pdf", b"fixture")
        assert not retry.replayed

    asyncio.run(with_db(dsn, scenario))


def test_concurrent_drafts_and_conflicts(dsn):
    async def scenario(pool):
        tenant = uuid4()
        admissions = AdmissionRepository(pool)
        repo = InvoiceRepository(pool)
        jobs = [await admissions.admit(tenant, str(i), "f.pdf", "pdf", b"fixture")
                for i in range(12)]
        identity = FiscalIdentity("CO", "900123456", "01", "FE", "0001")
        enriched = FiscalIdentity("CO", "900123456", "01", "FE", "0001", "a" * 96)
        draft = DraftData(Decimal("1190000.01"), "COP", "800987654", date(2027, 1, 1))
        results = await asyncio.gather(*(
            repo.persist_draft(tenant, j.job_id, identity if i % 2 else enriched, draft)
            for i, j in enumerate(jobs[:8])
        ))
        assert len({r.draft_id for r in results}) == 1
        assert sum(r.created for r in results) == 1
        assert await count(pool, tenant, "invoices") == 1
        assert await count(pool, tenant, "charge_drafts") == 1
        assert await count(pool, tenant, "job_invoices") == 8
        with pytest.raises(IdentityConflict):
            await repo.persist_draft(tenant, jobs[8].job_id,
                FiscalIdentity("CO", "900123456", "01", "FE", "0002", "a" * 96), draft)
        with pytest.raises(IdentityConflict):
            await repo.persist_draft(tenant, jobs[9].job_id,
                FiscalIdentity("CO", "900123456", "01", "FE", "0001", "b" * 96), draft)
        with pytest.raises(DraftConflict):
            await repo.persist_draft(tenant, jobs[10].job_id, identity,
                DraftData(Decimal("1190000.02"), "COP", "800987654", date(2027, 1, 1)))
        assert await count(pool, tenant, "job_invoices") == 8
        # A cross-tenant or nonexistent job fails the composite foreign key,
        # rolling back identity insertion as well.
        import psycopg
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            await repo.persist_draft(tenant, uuid4(),
                FiscalIdentity("CO", "900123456", "01", "FE", "0003"), draft)
        assert await count(pool, tenant, "invoices") == 1

    asyncio.run(with_db(dsn, scenario))


def test_invalid_identity_and_money():
    with pytest.raises(ValueError):
        FiscalIdentity("CO", "900123456", "01", None, "0001")
    with pytest.raises(ValueError):
        FiscalIdentity("CO", "900123456", "01", "", "0001", "invalid")
    with pytest.raises(ValueError):
        DraftData(Decimal("NaN"), "COP", "800987654", date(2027, 1, 1))
