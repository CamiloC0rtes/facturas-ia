"""Transactional finalization of a durable job (PR-05b).

One transaction, after processing, never during OCR/LLM:

1. lock the job row and check fencing (owner, version, lease);
2. for an automatic decision with a verified identity consistent with the
   extraction: resolve the invoice, link the job and create or reuse the unique
   draft inside a savepoint;
3. on an identity or draft conflict, roll back only the savepoint and persist
   review instead (never overwrite an existing draft);
4. write terminal status and result.

A lost commit leaves nothing behind (the attempt is retried or reviewed by the
checkpoint policy); a lost ACK finds a terminal job and creates nothing. Unique
indexes on invoices and charge_drafts are the final guard. A draft is internal
data, never a real charge.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass

from .fiscal import NoVerification, Unverified, VerifiedInvoice
from .invoice_repository import DraftConflict, IdentityConflict, InvoiceRepository
from .jobs import Job, LostLease
from .models import Decision, Hallazgo, Resultado, Severidad

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Finalized:
    status: str
    error_code: str | None
    draft_created: bool | None


def _digits(nit):
    return re.sub(r"\D", "", (nit or "").split("-")[0])


def _consistency(result: Resultado, verified: VerifiedInvoice) -> str | None:
    """The draft must be the extraction the rules approved, not a second reading."""
    f, cobro = result.factura, result.cobro
    if f is None or cobro is None:
        return "sin_cobro_candidato"
    if _digits(f.nit_emisor.valor) != verified.identity.issuer_tax_id:
        return "emisor_inconsistente"
    if _digits(f.nit_cliente.valor) != verified.draft.debtor_tax_id \
            or _digits(cobro.nit_cliente) != verified.draft.debtor_tax_id:
        return "deudor_inconsistente"
    if f.total.valor != verified.draft.amount or cobro.valor != verified.draft.amount:
        return "monto_inconsistente"
    if f.fecha_vencimiento.valor != verified.draft.due_date \
            or cobro.fecha_limite != verified.draft.due_date:
        return "vencimiento_inconsistente"
    return None


def _to_review(result: Resultado, regla: str, mensaje: str) -> None:
    result.decision = Decision.REVISION
    result.cobro = None
    result.hallazgos.append(Hallazgo(regla=regla, severidad=Severidad.ERROR, mensaje=mensaje))


class Finalizer:
    def __init__(self, pool, verifier=None):
        self.pool = pool
        self.verifier = verifier or NoVerification()
        self.invoices = InvoiceRepository(pool)

    async def _verify(self, job: Job, result: Resultado):
        if result.decision != Decision.AUTOMATICO:
            return None
        if result.fuente != "xml_dian":
            return Unverified("fuente_no_fiscal")  # PDF/LLM never creates a draft
        # Parsing is local and bounded by the ZIP/XML limits; keep it off the loop.
        return await asyncio.to_thread(self.verifier.verify, job.media_type, job.payload)

    async def finalize(self, job: Job, result: Resultado) -> Finalized:
        verdict = await self._verify(job, result)
        persisted, error_code = None, None
        if isinstance(verdict, Unverified):
            _to_review(result, "identidad_fiscal_no_verificada",
                       f"identidad fiscal no verificada: {verdict.reason}")
            error_code = "IDENTITY_UNVERIFIED"
        elif isinstance(verdict, VerifiedInvoice):
            problem = _consistency(result, verdict)
            if problem:
                _to_review(result, "identidad_inconsistente",
                           f"XML fiscal y extracción no coinciden: {problem}")
                error_code = "IDENTITY_INCONSISTENT"
                verdict = None

        async with self.pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute("""
                    SELECT 1 FROM processing_jobs
                    WHERE tenant_id=%s AND job_id=%s AND status='PROCESSING'
                      AND lease_owner=%s AND version=%s AND lease_until > clock_timestamp()
                    FOR UPDATE
                """, (job.tenant_id, job.job_id, job.owner, job.version))
                if await cur.fetchone() is None:
                    raise LostLease()
                if isinstance(verdict, VerifiedInvoice):
                    try:
                        async with conn.transaction():  # savepoint
                            persisted = await self.invoices.persist_in_transaction(
                                conn, job.tenant_id, job.job_id, verdict.identity, verdict.draft)
                    except (IdentityConflict, DraftConflict) as exc:
                        kind = "identidad" if isinstance(exc, IdentityConflict) else "borrador"
                        _to_review(result, "conflicto_fiscal",
                                   f"conflicto de {kind} con una factura ya registrada; "
                                   "no se sobrescribe")
                        error_code = "FISCAL_CONFLICT"
                    else:
                        if not persisted.created:
                            result.hallazgos.append(Hallazgo(
                                regla="factura_ya_registrada", severidad=Severidad.ADVERTENCIA,
                                mensaje="la factura ya tenía borrador; no se creó otro"))
                if result.decision == Decision.AUTOMATICO and persisted is not None:
                    status = "COMPLETED"
                elif result.decision == Decision.AUTOMATICO:
                    # Defensive: no path above should reach here with a draft candidate.
                    _to_review(result, "identidad_fiscal_pendiente",
                               "identidad fiscal y moneda requieren verificación independiente")
                    status, error_code = "REVIEW_REQUIRED", error_code or "IDENTITY_UNVERIFIED"
                elif result.decision == Decision.RECHAZADO:
                    status = "FAILED"
                else:
                    status = "REVIEW_REQUIRED"
                payload = result.model_dump(mode="json", exclude={"texto"})
                if persisted is not None and status == "COMPLETED":
                    payload["borrador"] = {
                        "invoice_id": str(persisted.invoice_id),
                        "draft_id": str(persisted.draft_id),
                        "creado": persisted.created,
                        "moneda": verdict.draft.currency,
                        "verificacion": verdict.method,
                    }
                await self._write(conn, job, status, payload, error_code)
        return Finalized(status, error_code, persisted.created if persisted else None)

    async def _write(self, conn, job: Job, status, payload, error_code):
        from psycopg.types.json import Jsonb
        await conn.execute("""
            UPDATE processing_jobs SET status=%s, result=%s, error_code=%s,
                lease_owner=NULL, lease_until=NULL, updated_at=clock_timestamp()
            WHERE tenant_id=%s AND job_id=%s
        """, (status, Jsonb(payload), error_code, job.tenant_id, job.job_id))
