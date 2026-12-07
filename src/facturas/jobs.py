"""Durable job state transitions. Database clock is authoritative."""
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID, uuid4


TERMINAL = frozenset({"COMPLETED", "REVIEW_REQUIRED", "FAILED"})
RETRY_BASE_SECONDS = 5
RETRY_MAX_SECONDS = 300

# One expression, shared by the reconciler and worker failures, names the reason
# a PROCESSING attempt must go to review because of external inference, or NULL.
# Sources: this job's attempts still SENDING or UNKNOWN (PR-06 ledger), any
# inference this job depends on that is UNKNOWN, invalid or rejected, and PR-05a
# intent markers without extraction (jobs claimed before the ledger existed).
_LLM_REVIEW = """CASE
    WHEN EXISTS (
        SELECT 1 FROM llm_attempts a
        WHERE a.tenant_id=j.tenant_id AND a.job_id=j.job_id AND a.status IN ('SENDING','UNKNOWN'))
      OR EXISTS (
        SELECT 1 FROM job_inferences ji JOIN llm_inferences li USING (tenant_id, inference_id)
        WHERE ji.tenant_id=j.tenant_id AND ji.job_id=j.job_id AND li.status='UNKNOWN')
      OR EXISTS (
        SELECT 1 FROM stage_artifacts i
        WHERE i.tenant_id=j.tenant_id AND i.job_id=j.job_id AND i.stage='LLM_INTENT'
          AND NOT EXISTS (
            SELECT 1 FROM stage_artifacts x
            WHERE x.tenant_id=i.tenant_id AND x.job_id=i.job_id
              AND x.stage='EXTRACTED' AND x.cache_key=i.cache_key))
      THEN 'LLM_OUTCOME_UNKNOWN'
    WHEN EXISTS (
        SELECT 1 FROM job_inferences ji JOIN llm_inferences li USING (tenant_id, inference_id)
        WHERE ji.tenant_id=j.tenant_id AND ji.job_id=j.job_id AND li.status='INVALID_OUTPUT')
      THEN 'LLM_INVALID_OUTPUT'
    WHEN EXISTS (
        SELECT 1 FROM job_inferences ji JOIN llm_inferences li USING (tenant_id, inference_id)
        WHERE ji.tenant_id=j.tenant_id AND ji.job_id=j.job_id AND li.status='REJECTED_PERMANENT')
      THEN 'LLM_REJECTED'
    END"""


def _disposition(protocol_ok: bool, llm_review: str | None, attempts: int, max_attempts: int,
                 retry_code: str):
    """Return (status, error_code) for an attempt that did not finish.

    Order matters: a legacy attempt (no intent protocol) or an external call that
    needs review is never retried; budget is checked after safety.
    """
    if not protocol_ok:
        # Pre-PR-05 behaviour: the attempt cannot prove that nothing was sent.
        return "REVIEW_REQUIRED", ("WORKER_LEASE_EXPIRED" if retry_code == "WORKER_LEASE_EXPIRED"
                                   else "PROCESSING_UNCERTAIN")
    if llm_review:
        return "REVIEW_REQUIRED", llm_review
    if attempts >= max_attempts:
        return "REVIEW_REQUIRED", "ATTEMPTS_EXHAUSTED"
    return "RETRY_PENDING", retry_code


async def _release(conn, tenant_id, job_id, attempts, status, error_code):
    """Leave PROCESSING. A retry gets a delayed outbox event in the same transaction.

    Requests this job left SENDING become UNKNOWN (with their inference), so other
    jobs stop waiting on them; a late response may still complete them.
    """
    await conn.execute("""
        WITH lost AS (
            UPDATE llm_attempts SET status='UNKNOWN', error_class='WorkerGone',
                finished_at=clock_timestamp()
            WHERE tenant_id=%s AND job_id=%s AND status='SENDING'
            RETURNING inference_id, attempt_id)
        UPDATE llm_inferences li SET status='UNKNOWN', lease_token=NULL, lease_until=NULL,
            updated_at=clock_timestamp()
        FROM lost WHERE li.tenant_id=%s AND li.inference_id=lost.inference_id
          AND li.current_attempt_id=lost.attempt_id AND li.status='IN_FLIGHT'
    """, (tenant_id, job_id, tenant_id))
    if status == "RETRY_PENDING":
        cur = await conn.execute("""
            UPDATE processing_jobs SET status='RETRY_PENDING', error_code=%s,
                lease_owner=NULL, lease_until=NULL, version=version+1,
                available_at=clock_timestamp() + least(%s, %s * power(2, greatest(%s - 1, 0)))
                    * (0.5 + random() / 2) * interval '1 second',
                updated_at=clock_timestamp()
            WHERE tenant_id=%s AND job_id=%s
            RETURNING available_at
        """, (error_code, RETRY_MAX_SECONDS, RETRY_BASE_SECONDS, attempts, tenant_id, job_id))
        available_at = (await cur.fetchone())[0]
        # Same notification contract as admission/reconciliation ("job is ready to
        # claim"), so workers that predate this migration still accept it.
        await conn.execute("""
            INSERT INTO outbox_events(tenant_id, event_id, job_id, event_type, available_at)
            VALUES (%s,%s,%s,'job.accepted',%s)
        """, (tenant_id, uuid4(), job_id, available_at))
    else:
        await conn.execute("""
            UPDATE processing_jobs SET status=%s, error_code=%s,
                lease_owner=NULL, lease_until=NULL, version=version+1,
                updated_at=clock_timestamp()
            WHERE tenant_id=%s AND job_id=%s
        """, (status, error_code, tenant_id, job_id))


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

    async def claim(self, tenant_id: UUID, job_id: UUID, *, lease_seconds=90,
                    checkpointed=False):
        """Claim a ready job. checkpointed=True only for processors that persist an
        intent marker before every external call; it makes the attempt retryable."""
        if lease_seconds < 1:
            raise ValueError("positive lease required")
        owner = str(uuid4())
        async with self.pool.connection() as conn:
            async with conn.transaction():
                # SET expressions read the old row: version+1 is the new version.
                cur = await conn.execute("""
                    UPDATE processing_jobs SET status='PROCESSING',
                        lease_owner=%s, lease_until=clock_timestamp()+%s*interval '1 second',
                        version=version+1, attempts=attempts+1, updated_at=clock_timestamp(),
                        checkpoint_epoch=CASE WHEN %s THEN version+1 ELSE NULL END
                    WHERE tenant_id=%s AND job_id=%s AND status IN ('PENDING','RETRY_PENDING')
                      AND available_at <= clock_timestamp()
                    RETURNING version, attempts, upload_id
                """, (owner, lease_seconds, bool(checkpointed), tenant_id, job_id))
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

    async def release_after_failure(self, job: Job, error_code="LOCAL_STAGE_FAILED"):
        """Fenced exit for a failed attempt: retry only when provably safe.

        Returns the new status. Raises LostLease if this worker no longer owns it.
        """
        async with self.pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(f"""
                    SELECT j.attempts, j.max_attempts, j.checkpoint_epoch = j.version,
                           {_LLM_REVIEW}
                    FROM processing_jobs j
                    WHERE j.tenant_id=%s AND j.job_id=%s AND j.status='PROCESSING'
                      AND j.lease_owner=%s AND j.version=%s AND j.lease_until > clock_timestamp()
                    FOR UPDATE
                """, (job.tenant_id, job.job_id, job.owner, job.version))
                row = await cur.fetchone()
                if row is None:
                    raise LostLease()
                attempts, max_attempts, protocol_ok, llm_review = row
                status, code = _disposition(bool(protocol_ok), llm_review, attempts,
                                            max_attempts, error_code)
                await _release(conn, job.tenant_id, job.job_id, attempts, status, code)
                return status

    async def disposition(self, tenant_id, job_id):
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT status FROM processing_jobs WHERE tenant_id=%s AND job_id=%s",
                (tenant_id, job_id))
            row = await cur.fetchone()
            return row[0] if row else None

    async def recover_expired(self, limit=100):
        """Resolve expired PROCESSING leases.

        Retried (RETRY_PENDING + delayed outbox event, same transaction) only when
        the attempt followed the intent protocol, no external call is unanswered
        and attempts remain. Otherwise review: an external inference may have been
        charged before the worker disappeared. Never a blind retry.
        """
        async with self.pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(f"""
                    SELECT j.tenant_id, j.job_id, j.attempts, j.max_attempts,
                           j.checkpoint_epoch IS NOT DISTINCT FROM j.version
                               AND j.checkpoint_epoch IS NOT NULL,
                           {_LLM_REVIEW}
                    FROM processing_jobs j
                    WHERE j.status='PROCESSING' AND j.lease_until <= clock_timestamp()
                    ORDER BY j.lease_until LIMIT %s FOR UPDATE SKIP LOCKED
                """, (limit,))
                rows = await cur.fetchall()
                for tenant_id, job_id, attempts, max_attempts, protocol_ok, llm_review in rows:
                    status, code = _disposition(bool(protocol_ok), llm_review, attempts,
                                                max_attempts, "WORKER_LEASE_EXPIRED")
                    await _release(conn, tenant_id, job_id, attempts, status, code)
                return len(rows)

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
