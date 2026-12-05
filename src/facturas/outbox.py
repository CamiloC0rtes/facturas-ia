"""Transactional outbox relay storage. No transaction spans broker I/O."""
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID, uuid4


@dataclass(frozen=True)
class OutboxEvent:
    tenant_id: UUID
    event_id: UUID
    job_id: UUID
    event_type: str
    schema_version: int
    attempts: int
    claim_token: UUID


class OutboxRepository:
    def __init__(self, pool):
        self.pool = pool

    async def claim(self, *, limit: int = 1, lease_seconds: int = 60) -> list[OutboxEvent]:
        if limit < 1 or lease_seconds < 1:
            raise ValueError("positive claim limits required")
        token = uuid4()
        async with self.pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute("""
                    WITH candidates AS (
                        SELECT tenant_id, event_id FROM outbox_events
                        WHERE published_at IS NULL AND available_at <= clock_timestamp()
                          AND (claim_until IS NULL OR claim_until <= clock_timestamp())
                        ORDER BY available_at, created_at, event_id
                        LIMIT %s FOR UPDATE SKIP LOCKED
                    )
                    UPDATE outbox_events e
                    SET claim_token=%s,
                        claim_until=clock_timestamp() + %s * interval '1 second',
                        attempts=e.attempts+1
                    FROM candidates c
                    WHERE e.tenant_id=c.tenant_id AND e.event_id=c.event_id
                    RETURNING e.tenant_id, e.event_id, e.job_id, e.event_type,
                              e.schema_version, e.attempts, e.claim_token
                """, (limit, token, lease_seconds))
                return [OutboxEvent(*row) for row in await cur.fetchall()]

    async def published(self, event: OutboxEvent) -> bool:
        async with self.pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute("""
                    UPDATE outbox_events
                    SET published_at=clock_timestamp(), claim_token=NULL, claim_until=NULL
                    WHERE tenant_id=%s AND event_id=%s AND claim_token=%s
                      AND published_at IS NULL AND claim_until > clock_timestamp()
                """, (event.tenant_id, event.event_id, event.claim_token))
                return cur.rowcount == 1

    async def defer(self, event: OutboxEvent, delay_seconds: float) -> bool:
        if not 0 < delay_seconds <= 3600:
            raise ValueError("invalid retry delay")
        async with self.pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute("""
                    UPDATE outbox_events SET claim_token=NULL, claim_until=NULL,
                        available_at=clock_timestamp() + %s * interval '1 second'
                    WHERE tenant_id=%s AND event_id=%s AND claim_token=%s
                      AND published_at IS NULL AND claim_until > clock_timestamp()
                """, (delay_seconds, event.tenant_id, event.event_id, event.claim_token))
                return cur.rowcount == 1
