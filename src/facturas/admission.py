"""Durable request admission; no broker or provider calls in the transaction."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from uuid import UUID, uuid4


class IdempotencyConflict(Exception):
    """A request key was reused with different processing input."""


@dataclass(frozen=True)
class Admission:
    job_id: UUID
    status: str
    replayed: bool


def request_hash(payload: bytes, media_type: str) -> str:
    # The filename is display metadata, not a processing parameter.
    digest = hashlib.sha256()
    digest.update(b"facturas-admission-v1\0")
    digest.update(media_type.encode("ascii"))
    digest.update(b"\0")
    digest.update(payload)
    return digest.hexdigest()


class AdmissionRepository:
    def __init__(self, pool):
        self.pool = pool

    async def admit(self, tenant_id: UUID, key: str, filename: str,
                    media_type: str, payload: bytes) -> Admission:
        if not key.strip() or len(key) > 200:
            raise ValueError("invalid idempotency key")
        if media_type not in {"pdf", "xml", "zip"} or not payload:
            raise ValueError("invalid document")
        fingerprint = request_hash(payload, media_type)
        content_hash = hashlib.sha256(payload).hexdigest()
        upload_id, job_id, event_id = uuid4(), uuid4(), uuid4()
        async with self.pool.connection() as conn:
            async with conn.transaction():
                # Serialize competing requests for the same tenant/key only.
                # A 64-bit hash collision merely serializes unrelated requests.
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (str(tenant_id) + ":" + key,),
                )
                cur = await conn.execute("""
                    SELECT i.request_hash, i.job_id, j.status
                    FROM request_idempotency i
                    JOIN processing_jobs j USING (tenant_id, job_id)
                    WHERE i.tenant_id = %s AND i.idempotency_key = %s
                """, (tenant_id, key))
                existing = await cur.fetchone()
                if existing is not None:
                    if existing[0] != fingerprint:
                        raise IdempotencyConflict()
                    return Admission(existing[1], existing[2], True)
                await conn.execute("""
                    INSERT INTO uploads (tenant_id, upload_id, sha256, filename,
                                         media_type, payload, size_bytes)
                    VALUES (%s,%s,%s,%s,%s,%s,%s)
                """, (tenant_id, upload_id, content_hash, filename,
                      media_type, payload, len(payload)))
                await conn.execute("""
                    INSERT INTO processing_jobs (tenant_id, job_id, upload_id)
                    VALUES (%s,%s,%s)
                """, (tenant_id, job_id, upload_id))
                await conn.execute("""
                    INSERT INTO request_idempotency (tenant_id, idempotency_key, request_hash, job_id)
                    VALUES (%s,%s,%s,%s)
                """, (tenant_id, key, fingerprint, job_id))
                await conn.execute("""
                    INSERT INTO outbox_events (tenant_id, event_id, job_id, event_type)
                    VALUES (%s,%s,%s,'job.accepted')
                """, (tenant_id, event_id, job_id))
            # Transaction context has committed successfully before returning.
            return Admission(job_id, "PENDING", False)

    async def status(self, tenant_id: UUID, job_id: UUID):
        async with self.pool.connection() as conn:
            cur = await conn.execute("""
                SELECT job_id, status, error_code, created_at, updated_at
                FROM processing_jobs WHERE tenant_id = %s AND job_id = %s
            """, (tenant_id, job_id))
            row = await cur.fetchone()
            if row is None:
                return None
            return dict(zip(("job_id", "status", "error_code", "created_at", "updated_at"), row))

    async def result(self, tenant_id: UUID, job_id: UUID):
        async with self.pool.connection() as conn:
            cur = await conn.execute("""
                SELECT status, result, error_code FROM processing_jobs
                WHERE tenant_id=%s AND job_id=%s
            """, (tenant_id, job_id))
            row = await cur.fetchone()
            if row is None:
                return None
            return dict(zip(("status", "result", "error_code"), row))
