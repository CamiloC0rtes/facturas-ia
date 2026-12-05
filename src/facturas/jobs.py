"""Durable job state transitions. Database clock is authoritative."""
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID, uuid4


TERMINAL = frozenset({"COMPLETED", "REVIEW_REQUIRED", "FAILED"})


class LostLease(Exception):
    pass


@dataclass(frozen=True)
class Job:
    tenant_id: UUID
    job_id: UUID
    owner: str
    version: int
    attempts: int
    filename: str
    media_type: str
    payload: bytes


class JobRepository:
    def __init__(self, pool):
        self.pool = pool

    async def claim(self, tenant_id: UUID, job_id: UUID, *, lease_seconds=90):
        if lease_seconds < 1:
            raise ValueError("positive lease required")
        owner = str(uuid4())
        async with self.pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute("""
                    UPDATE processing_jobs SET status='PROCESSING',
                        lease_owner=%s, lease_until=clock_timestamp()+%s*interval '1 second',
                        version=version+1, attempts=attempts+1, updated_at=clock_timestamp()
                    WHERE tenant_id=%s AND job_id=%s AND status IN ('PENDING','RETRY_PENDING')
                      AND available_at <= clock_timestamp()
                    RETURNING version, attempts, upload_id
                """, (owner, lease_seconds, tenant_id, job_id))
                row = await cur.fetchone()
                if row is None:
                    return None
                version, attempts, upload_id = row
                cur = await conn.execute("""
                    SELECT filename, media_type, payload FROM uploads
                    WHERE tenant_id=%s AND upload_id=%s
                """, (tenant_id, upload_id))
                return Job(tenant_id, job_id, owner, version, attempts, *(await cur.fetchone()))

    async def heartbeat(self, job: Job, lease_seconds=90):
        if lease_seconds < 1:
            raise ValueError("positive lease required")
        async with self.pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute("""
                    UPDATE processing_jobs SET lease_until=clock_timestamp()+%s*interval '1 second',
                        updated_at=clock_timestamp()
                    WHERE tenant_id=%s AND job_id=%s AND status='PROCESSING'
                      AND lease_owner=%s AND version=%s AND lease_until > clock_timestamp()
                """, (lease_seconds, job.tenant_id, job.job_id, job.owner, job.version))
                return cur.rowcount == 1

    async def complete(self, job: Job, status: str, result: dict | None, error_code=None):
        from psycopg.types.json import Jsonb
        if status not in TERMINAL:
            raise ValueError("terminal status required")
        async with self.pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute("""
                    UPDATE processing_jobs SET status=%s, result=%s, error_code=%s,
                        lease_owner=NULL, lease_until=NULL, updated_at=clock_timestamp()
                    WHERE tenant_id=%s AND job_id=%s AND status='PROCESSING'
                      AND lease_owner=%s AND version=%s AND lease_until > clock_timestamp()
                """, (status, Jsonb(result) if result is not None else None, error_code,
                      job.tenant_id, job.job_id, job.owner, job.version))
                if cur.rowcount != 1:
                    raise LostLease()

    async def disposition(self, tenant_id, job_id):
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT status FROM processing_jobs WHERE tenant_id=%s AND job_id=%s",
                (tenant_id, job_id))
            row = await cur.fetchone()
            return row[0] if row else None

    async def recover_expired(self, limit=100):
        """Conservative recovery until durable LLM attempts exist.

        Expired PROCESSING jobs require review, since an external inference
        may have been charged before the worker disappeared. Do not retry blindly.
        """
        async with self.pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute("""
                    WITH expired AS (
                        SELECT tenant_id, job_id FROM processing_jobs
                        WHERE status='PROCESSING' AND lease_until <= clock_timestamp()
                        ORDER BY lease_until LIMIT %s FOR UPDATE SKIP LOCKED
                    )
                    UPDATE processing_jobs j SET status='REVIEW_REQUIRED',
                        error_code='WORKER_LEASE_EXPIRED', lease_owner=NULL, lease_until=NULL,
                        version=j.version+1, updated_at=clock_timestamp()
                    FROM expired e WHERE j.tenant_id=e.tenant_id AND j.job_id=e.job_id
                    RETURNING j.job_id
                """, (limit,))
                return len(await cur.fetchall())

    async def reconcile_pending(self, limit=100, grace_seconds=120):
        """Re-notify pending jobs whose last confirmed event is old.

        Covers lost/dead-lettered notifications. Row lock serializes reconcilers;
        a new unpublished event prevents repeated notifications during outages.
        """
        if min(limit, grace_seconds) < 1:
            raise ValueError("positive reconciliation limits required")
        async with self.pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute("""
                    SELECT j.tenant_id, j.job_id FROM processing_jobs j
                    WHERE j.status IN ('PENDING','RETRY_PENDING')
                      AND j.available_at <= clock_timestamp()
                      AND j.created_at <= clock_timestamp()-%s*interval '1 second'
                      AND NOT EXISTS (
                        SELECT 1 FROM outbox_events e
                        WHERE e.tenant_id=j.tenant_id AND e.job_id=j.job_id
                          AND (e.published_at IS NULL OR
                               e.published_at > clock_timestamp()-%s*interval '1 second'))
                    ORDER BY j.created_at LIMIT %s FOR UPDATE OF j SKIP LOCKED
                """, (grace_seconds, grace_seconds, limit))
                rows = await cur.fetchall()
                for tenant, job_id in rows:
                    await conn.execute("""
                        INSERT INTO outbox_events(tenant_id,event_id,job_id,event_type)
                        VALUES (%s,%s,%s,'job.accepted')
                    """, (tenant, uuid4(), job_id))
                return len(rows)
