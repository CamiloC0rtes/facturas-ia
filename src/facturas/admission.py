"""Durable request admission; no broker or provider calls in the transaction."""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from uuid import UUID, uuid4


class IdempotencyConflict(Exception):
    """A request key was reused with different processing input."""


class Backpressure(Exception):
    """Admission refused before anything was stored. Safe to retry with the
    same idempotency key after `retry_after` seconds.

    status_code 429: this tenant's quota (its own backlog); 503: the whole
    system is saturated or falling behind.
    """

    def __init__(self, status_code: int, retry_after: int, reason: str):
        super().__init__(reason)
        self.status_code = status_code
        self.retry_after = retry_after
        self.reason = reason


@dataclass(frozen=True)
class AdmissionLimits:
    tenant_jobs: int = 1000
    tenant_bytes: int = 2 * 1024 ** 3
    global_jobs: int = 10000
    max_age_seconds: int = 3600

    @classmethod
    def from_env(cls):
        value = cls(
            tenant_jobs=int(os.getenv("FACTURAS_MAX_TENANT_BACKLOG", cls.tenant_jobs)),
            tenant_bytes=int(os.getenv("FACTURAS_MAX_TENANT_BACKLOG_BYTES", cls.tenant_bytes)),
            global_jobs=int(os.getenv("FACTURAS_MAX_GLOBAL_BACKLOG", cls.global_jobs)),
            max_age_seconds=int(os.getenv("FACTURAS_MAX_BACKLOG_AGE_SECONDS",
                                          cls.max_age_seconds)))
        if min(value.tenant_jobs, value.tenant_bytes, value.global_jobs,
               value.max_age_seconds) < 1:
            raise ValueError("admission limits must be positive")
        return value


ACTIVE = "('PENDING','PROCESSING','RETRY_PENDING')"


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
    def __init__(self, pool, limits: AdmissionLimits | None = None):
        self.pool = pool
        # None: no backpressure (tests, scripts). The API passes from_env().
        self.limits = limits

    async def _check_backpressure(self, conn, tenant_id: UUID, size: int):
        """Approximate under concurrency (no global lock): a few admissions may
        overshoot by the number of concurrent requests. Checked after the
        idempotent replay, so a retried request still gets its existing job."""
        limits = self.limits
        cur = await conn.execute(f"""
            SELECT count(*), coalesce(sum(u.size_bytes), 0)
            FROM processing_jobs j JOIN uploads u USING (tenant_id, upload_id)
            WHERE j.tenant_id=%s AND j.status IN {ACTIVE}
        """, (tenant_id,))
        jobs, size_bytes = await cur.fetchone()
        if jobs + 1 > limits.tenant_jobs:
            raise Backpressure(429, 30, "tenant backlog quota exceeded")
        if size_bytes + size > limits.tenant_bytes:
            raise Backpressure(429, 30, "tenant backlog bytes quota exceeded")
        cur = await conn.execute(f"""
            SELECT count(*), coalesce(extract(epoch FROM clock_timestamp()
                       - min(created_at) FILTER (WHERE status='PENDING')), 0)
            FROM processing_jobs WHERE status IN {ACTIVE}
        """)
        total, oldest = await cur.fetchone()
        if total + 1 > limits.global_jobs:
            raise Backpressure(503, 10, "global backlog limit reached")
        if oldest > limits.max_age_seconds:
            raise Backpressure(503, 30, "processing is falling behind")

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
                if self.limits is not None:
                    await self._check_backpressure(conn, tenant_id, len(payload))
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
