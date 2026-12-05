"""Durable fiscal identity and draft persistence.

Inputs must already be verified by the caller; this module does not verify
DIAN signatures, infer prefixes or authorize charges. Conflicts are explicit.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4


class IdentityConflict(Exception):
    pass


class DraftConflict(Exception):
    pass


@dataclass(frozen=True)
class FiscalIdentity:
    issuer_country: str
    issuer_tax_id: str
    document_type: str
    prefix: str
    number: str
    cufe: str | None = None

    def __post_init__(self):
        if not re.fullmatch(r"[A-Z]{2}", self.issuer_country):
            raise ValueError("invalid issuer country")
        for value in (self.issuer_tax_id, self.document_type, self.number):
            if not value or value != value.strip():
                raise ValueError("incomplete or noncanonical identity")
        if not isinstance(self.prefix, str) or self.prefix != self.prefix.strip():
            raise ValueError("prefix must be explicitly known")
        if self.cufe is not None:
            normalized = self.cufe.lower()
            if not re.fullmatch(r"[0-9a-f]{96}", normalized):
                raise ValueError("invalid CUFE format")
            object.__setattr__(self, "cufe", normalized)

    @property
    def business_key(self):
        return (self.issuer_country, self.issuer_tax_id, self.document_type,
                self.prefix, self.number)


@dataclass(frozen=True)
class DraftData:
    amount: Decimal
    currency: str
    debtor_tax_id: str
    due_date: date

    def __post_init__(self):
        if not isinstance(self.amount, Decimal) or not self.amount.is_finite() or self.amount < 0:
            raise ValueError("invalid amount")
        if not re.fullmatch(r"[A-Z]{3}", self.currency):
            raise ValueError("invalid currency")
        if not self.debtor_tax_id or self.debtor_tax_id != self.debtor_tax_id.strip():
            raise ValueError("invalid debtor")


@dataclass(frozen=True)
class PersistedDraft:
    invoice_id: UUID
    draft_id: UUID
    created: bool


class InvoiceRepository:
    def __init__(self, pool):
        self.pool = pool

    async def persist_draft(self, tenant_id: UUID, job_id: UUID,
                            identity: FiscalIdentity, draft: DraftData) -> PersistedDraft:
        async with self.pool.connection() as conn:
            async with conn.transaction():
                return await self.persist_in_transaction(conn, tenant_id, job_id, identity, draft)

    async def persist_in_transaction(self, conn, tenant_id: UUID, job_id: UUID,
                                     identity: FiscalIdentity, draft: DraftData) -> PersistedDraft:
        """Caller must own a transaction and validate worker fencing before use.

        A tenant-wide advisory lock is intentionally conservative for this MVP:
        it serializes identity resolution even when a CUFE was previously absent.
        Unique indexes are the final database-level guard.
        """
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            ("invoice-identity:" + str(tenant_id),),
        )
        cur = await conn.execute("""
            SELECT invoice_id, cufe, issuer_country, issuer_tax_id, document_type,
                   invoice_prefix, invoice_number
            FROM invoices WHERE tenant_id = %s AND (
                (issuer_country, issuer_tax_id, document_type, invoice_prefix, invoice_number)
                    = (%s,%s,%s,%s,%s)
                OR cufe = %s)
            FOR UPDATE
        """, (tenant_id, *identity.business_key, identity.cufe))
        rows = await cur.fetchall()
        if len(rows) > 1:
            raise IdentityConflict("CUFE and business key refer to different invoices")
        if rows:
            invoice_id, stored_cufe, *business_key = rows[0]
            if tuple(business_key) != identity.business_key:
                raise IdentityConflict("CUFE matches a different business key")
            if stored_cufe and identity.cufe and stored_cufe != identity.cufe:
                raise IdentityConflict("business key has a different CUFE")
            if stored_cufe is None and identity.cufe is not None:
                await conn.execute(
                    "UPDATE invoices SET cufe=%s WHERE tenant_id=%s AND invoice_id=%s",
                    (identity.cufe, tenant_id, invoice_id),
                )
        else:
            invoice_id = uuid4()
            await conn.execute("""
                INSERT INTO invoices (tenant_id, invoice_id, cufe, issuer_country,
                                      issuer_tax_id, document_type, invoice_prefix, invoice_number)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            """, (tenant_id, invoice_id, identity.cufe, *identity.business_key))
        await conn.execute("""
            INSERT INTO job_invoices (tenant_id, job_id, invoice_id)
            VALUES (%s,%s,%s) ON CONFLICT DO NOTHING
        """, (tenant_id, job_id, invoice_id))
        draft_id = uuid4()
        cur = await conn.execute("""
            INSERT INTO charge_drafts (tenant_id, invoice_id, draft_id, amount,
                                       currency, debtor_tax_id, due_date)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (tenant_id, invoice_id) DO NOTHING
            RETURNING draft_id
        """, (tenant_id, invoice_id, draft_id, draft.amount, draft.currency,
              draft.debtor_tax_id, draft.due_date))
        if await cur.fetchone() is not None:
            return PersistedDraft(invoice_id, draft_id, True)
        cur = await conn.execute("""
            SELECT draft_id, amount, currency, debtor_tax_id, due_date
            FROM charge_drafts WHERE tenant_id=%s AND invoice_id=%s
            FOR UPDATE
        """, (tenant_id, invoice_id))
        existing = await cur.fetchone()
        if existing is None or tuple(existing[1:]) != (
            draft.amount, draft.currency, draft.debtor_tax_id, draft.due_date
        ):
            raise DraftConflict("existing draft has different monetary or debtor data")
        return PersistedDraft(invoice_id, existing[0], False)
