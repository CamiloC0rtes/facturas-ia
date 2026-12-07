"""PR-05b gates: transactional finalization against disposable PostgreSQL.

Real worker, pipeline, checkpoints and repositories. Structural (unsigned)
verification is explicitly enabled here; it is fixture-only by design.
"""
import asyncio
from uuid import uuid4

import pytest

from facturas.admission import AdmissionRepository
from facturas.checkpoints import CheckpointRepository
from facturas.finalization import Finalizer
from facturas.fiscal import StructuralXmlVerification
from facturas.jobs import JobRepository, LostLease
from facturas.worker import PipelineProcessor, Worker
from fiscal_fixtures import invoice_xml, invoice_zip
from test_checkpoints import (  # shared helpers and fixtures
    PDF, InlineOCR, Message, dsn, expire_lease, make_ready, run,  # noqa: F401
)


def worker_for(pool, finalizer=None, ocr=None):
    finalizer = finalizer or Finalizer(pool, StructuralXmlVerification())
    processor = PipelineProcessor(ocr or InlineOCR(), None, CheckpointRepository(pool))
    return Worker(JobRepository(pool), processor, finalizer=finalizer)


async def admit(pool, tenant, payload, media="xml"):
    return (await AdmissionRepository(pool).admit(
        tenant, str(uuid4()), f"f.{media}", media, payload)).job_id


async def outcome(pool, tenant, job_id):
    return await AdmissionRepository(pool).result(tenant, job_id)


async def count(pool, tenant, table, job_id=None):
    assert table in {"charge_drafts", "invoices", "job_invoices"}
    extra, args = ("AND job_id=%s", (tenant, job_id)) if job_id else ("", (tenant,))
    async with pool.connection() as conn:
        cur = await conn.execute(f"SELECT count(*) FROM {table} WHERE tenant_id=%s {extra}", args)
        return (await cur.fetchone())[0]


async def draft(pool, tenant):
    async with pool.connection() as conn:
        cur = await conn.execute("""SELECT amount::text, currency, debtor_tax_id
            FROM charge_drafts WHERE tenant_id=%s""", (tenant,))
        return await cur.fetchall()


async def handle(worker, tenant, job_id):
    message = Message(tenant, job_id)
    await worker.handle(message)
    return message.actions


def rules(result):
    return [h["regla"] for h in result["hallazgos"]]


def test_verified_invoice_completes_once_and_lost_ack_is_harmless(dsn):
    async def scenario(pool):
        tenant, worker = uuid4(), worker_for(pool)
        job_id = await admit(pool, tenant, invoice_xml())
        assert await handle(worker, tenant, job_id) == ["ack"]
        got = await outcome(pool, tenant, job_id)
        assert (got["status"], got["error_code"]) == ("COMPLETED", None)
        result = got["result"]
        assert result["decision"] == "automatico" and "texto" not in result
        assert result["cobro"]["valor"] == "1190000.00"
        assert result["borrador"]["creado"] is True
        assert result["borrador"]["moneda"] == "COP"
        assert result["borrador"]["verificacion"] == "xml-structural-unsigned"
        assert await draft(pool, tenant) == [("1190000.00", "COP", "800987654")]

        # Lost ACK: the same notification is redelivered after the commit.
        assert await handle(worker, tenant, job_id) == ["ack"]
        assert await count(pool, tenant, "charge_drafts") == 1

        # The same invoice submitted again (new idempotency key): linked, no new draft.
        again = await admit(pool, tenant, invoice_zip(), "zip")
        assert await handle(worker, tenant, again) == ["ack"]
        got = await outcome(pool, tenant, again)
        assert got["status"] == "COMPLETED"
        assert got["result"]["borrador"]["creado"] is False
        assert got["result"]["borrador"]["draft_id"] == result["borrador"]["draft_id"]
        assert "factura_ya_registrada" in rules(got["result"])
        assert await count(pool, tenant, "charge_drafts") == 1
        assert await count(pool, tenant, "job_invoices") == 2

        # Concurrent jobs for one new invoice: exactly one draft is created.
        ids = [await admit(pool, tenant, invoice_xml(numero="2048")) for _ in range(4)]
        await asyncio.gather(*(handle(worker_for(pool), tenant, j) for j in ids))
        created = [(await outcome(pool, tenant, j))["result"]["borrador"]["creado"] for j in ids]
        assert sorted(created) == [False, False, False, True]
        assert await count(pool, tenant, "charge_drafts") == 2

    run(dsn, scenario)


def test_lost_final_commit_leaves_nothing_and_retry_creates_one_draft(dsn):
    async def scenario(pool):
        tenant, ocr = uuid4(), InlineOCR()

        class CommitLost(Finalizer):
            async def _write(self, conn, job, status, payload, error_code):
                raise ConnectionError("simulated commit failure after draft insert")

        job_id = await admit(pool, tenant, invoice_zip(), "zip")
        assert await handle(worker_for(pool, CommitLost(pool, StructuralXmlVerification()), ocr),
                            tenant, job_id) == [("reject", False)]
        # Draft, invoice and link rolled back together; the job is still owned.
        for table in ("charge_drafts", "invoices", "job_invoices"):
            assert await count(pool, tenant, table) == 0
        assert (await outcome(pool, tenant, job_id))["status"] == "PROCESSING"

        await expire_lease(pool, tenant, job_id)
        assert await JobRepository(pool).recover_expired() >= 1  # global sweep: other expired jobs may exist
        assert (await outcome(pool, tenant, job_id))["status"] == "RETRY_PENDING"
        await make_ready(pool, tenant, job_id)
        assert await handle(worker_for(pool, ocr=ocr), tenant, job_id) == ["ack"]
        got = await outcome(pool, tenant, job_id)
        assert got["status"] == "COMPLETED" and got["result"]["borrador"]["creado"] is True
        assert await count(pool, tenant, "charge_drafts") == 1
        assert ocr.calls["extraer_texto"] == 1  # the ZIP's PDF text came from TEXT_READY

    run(dsn, scenario)


@pytest.mark.parametrize("change", [
    dict(total="1190000.01", iva="190000.01"),      # different amount, same identity
    dict(currency="USD"),                          # different currency
    dict(debtor="860002964", debtor_dv="4"),       # different debtor
    dict(numero="1025", cufe="SAME"),              # same CUFE, different number
    dict(cufe="e" * 96),                           # same number, different CUFE
])
def test_fiscal_conflicts_go_to_review_without_overwrite(dsn, change):
    async def scenario(pool):
        tenant, worker = uuid4(), worker_for(pool)
        first = await admit(pool, tenant, invoice_xml())
        await handle(worker, tenant, first)
        assert (await outcome(pool, tenant, first))["status"] == "COMPLETED"
        before = await draft(pool, tenant)

        kwargs = dict(change)
        if kwargs.get("cufe") == "SAME":
            from fiscal_fixtures import cufe_for
            kwargs["cufe"] = cufe_for("FE1024")
        conflicting = await admit(pool, tenant, invoice_xml(**kwargs))
        assert await handle(worker, tenant, conflicting) == ["ack"]
        got = await outcome(pool, tenant, conflicting)
        assert (got["status"], got["error_code"]) == ("REVIEW_REQUIRED", "FISCAL_CONFLICT")
        assert got["result"]["cobro"] is None and "borrador" not in got["result"]
        assert "conflicto_fiscal" in rules(got["result"])
        assert await draft(pool, tenant) == before
        assert await count(pool, tenant, "invoices") == 1
        assert await count(pool, tenant, "job_invoices", conflicting) == 0  # savepoint undone

    run(dsn, scenario)


def test_unverified_or_non_fiscal_sources_never_create_drafts(dsn):
    async def scenario(pool):
        tenant = uuid4()
        # Default policy: nothing is verified.
        job_id = await admit(pool, tenant, invoice_xml())
        await handle(worker_for(pool, Finalizer(pool)), tenant, job_id)
        got = await outcome(pool, tenant, job_id)
        assert (got["status"], got["error_code"]) == ("REVIEW_REQUIRED", "IDENTITY_UNVERIFIED")
        assert got["result"]["cobro"] is None
        assert "identidad_fiscal_no_verificada" in rules(got["result"])

        # Structural policy, but the XML omits the currency: not assumed to be COP.
        job_id = await admit(pool, tenant, invoice_xml(numero="3000", omit={"currency"}))
        await handle(worker_for(pool), tenant, job_id)
        got = await outcome(pool, tenant, job_id)
        assert (got["status"], got["error_code"]) == ("REVIEW_REQUIRED", "IDENTITY_UNVERIFIED")
        assert any("moneda_ausente" in h["mensaje"] for h in got["result"]["hallazgos"])

        # DIAN rejection: the pipeline already sends it to review; no identity check needed.
        job_id = await admit(pool, tenant, invoice_xml(numero="3001", response_code="04"))
        await handle(worker_for(pool), tenant, job_id)
        got = await outcome(pool, tenant, job_id)
        assert (got["status"], got["error_code"]) == ("REVIEW_REQUIRED", None)

        # PDF path: whatever the decision, never a draft.
        job_id = await admit(pool, tenant, PDF, "pdf")
        await handle(worker_for(pool), tenant, job_id)
        got = await outcome(pool, tenant, job_id)
        assert got["status"] in {"REVIEW_REQUIRED", "FAILED"} and got["result"]["cobro"] is None

        assert await count(pool, tenant, "charge_drafts") == 0

    run(dsn, scenario)


def test_stale_worker_cannot_finalize(dsn):
    async def scenario(pool):
        tenant, jobs = uuid4(), JobRepository(pool)
        job_id = await admit(pool, tenant, invoice_xml())
        processor = PipelineProcessor(InlineOCR(), None, CheckpointRepository(pool))
        stale = await jobs.claim(tenant, job_id, checkpointed=True)
        result = await processor(stale)
        await expire_lease(pool, tenant, job_id)
        assert await jobs.recover_expired() >= 1  # global sweep: other expired jobs may exist
        with pytest.raises(LostLease):
            await Finalizer(pool, StructuralXmlVerification()).finalize(stale, result)
        assert await count(pool, tenant, "charge_drafts") == 0
        assert (await outcome(pool, tenant, job_id))["status"] == "RETRY_PENDING"

    run(dsn, scenario)
