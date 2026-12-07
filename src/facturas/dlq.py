"""Audited handling of dead-lettered notifications (PR-07b).

The DLQ is diagnostic: PostgreSQL is the source of truth. A dead message is
never pushed back to the work queue as is. For each one, in one transaction,
the operator's run records an audit row and, only if the job is still waiting
(PENDING / RETRY_PENDING) and has no unpublished event, creates a fresh outbox
event; the relay then publishes it normally. The dead message is acknowledged
only after that commit (a crash in between leaves it in the DLQ; replaying it
again is harmless because workers claim jobs atomically).

Invalid messages stop the run and stay in the DLQ unless the operator passes
--discard-invalid, so nothing is dropped by accident and no requeue loop is
possible. Bodies are not stored, only their SHA-256 and the ids they named.

    python -m facturas.dlq inspect
    python -m facturas.dlq replay --actor ops@example.com --reason "relay outage 14:00" \
        [--limit 100] [--discard-invalid]
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections import Counter
from uuid import uuid4

from .broker import DEAD_QUEUE, topology
from .worker import decode_message

WAITING = ("PENDING", "RETRY_PENDING")


async def replay_dead_letters(pool, queue, *, actor: str, reason: str, limit: int = 100,
                              discard_invalid: bool = False) -> Counter:
    actor, reason = (actor or "").strip(), (reason or "").strip()
    if not actor or not reason:
        raise ValueError("actor and reason are required")
    if not 1 <= limit <= 10000:
        raise ValueError("limit must be between 1 and 10000")
    outcomes = Counter()
    for _ in range(limit):
        message = await queue.get(no_ack=False, fail=False, timeout=10)
        if message is None:
            break
        body_hash = hashlib.sha256(message.body).hexdigest()
        try:
            tenant_id, job_id = decode_message(message.body)
        except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
            if not discard_invalid:
                await message.nack(requeue=True)
                outcomes["STOPPED_ON_INVALID"] += 1
                break
            tenant_id = job_id = None
        async with pool.connection() as conn:
            async with conn.transaction():
                status = None
                if job_id is not None:
                    cur = await conn.execute("""
                        SELECT status FROM processing_jobs
                        WHERE tenant_id=%s AND job_id=%s FOR UPDATE
                    """, (tenant_id, job_id))
                    row = await cur.fetchone()
                    status = row[0] if row else None
                if job_id is None:
                    outcome = "DISCARDED_INVALID"
                elif status is None:
                    outcome = "DISCARDED_UNKNOWN_JOB"
                elif status in WAITING:
                    outcome = "REQUEUED_VIA_OUTBOX"
                    await conn.execute("""
                        INSERT INTO outbox_events(tenant_id, event_id, job_id, event_type)
                        SELECT %s, %s, %s, 'job.accepted'
                        WHERE NOT EXISTS (
                            SELECT 1 FROM outbox_events
                            WHERE tenant_id=%s AND job_id=%s AND published_at IS NULL)
                    """, (tenant_id, uuid4(), job_id, tenant_id, job_id))
                elif status == "PROCESSING":
                    outcome = "DISCARDED_IN_PROGRESS"  # lease/reconciler own it
                else:
                    outcome = "DISCARDED_TERMINAL"
                await conn.execute("""
                    INSERT INTO dlq_replays(replay_id, actor, reason, message_id, body_sha256,
                                            tenant_id, job_id, job_status, outcome)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """, (uuid4(), actor, reason, (message.message_id or None), body_hash,
                      tenant_id, job_id, status, outcome))
        await message.ack()
        outcomes[outcome] += 1
    return outcomes


async def _cli(argv=None):
    import argparse
    import aio_pika
    from psycopg_pool import AsyncConnectionPool
    from .db import connection_kwargs
    parser = argparse.ArgumentParser(prog="python -m facturas.dlq")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("inspect", help="count dead-lettered messages without consuming them")
    replay = sub.add_parser("replay", help="audited, database-driven replay")
    replay.add_argument("--actor", required=True)
    replay.add_argument("--reason", required=True)
    replay.add_argument("--limit", type=int, default=100)
    replay.add_argument("--discard-invalid", action="store_true")
    args = parser.parse_args(argv)
    connection = await aio_pika.connect_robust(os.environ["FACTURAS_AMQP_URL"], timeout=10)
    async with connection:
        channel = await connection.channel()
        await topology(channel)
        queue = await channel.declare_queue(DEAD_QUEUE, passive=True)
        if args.command == "inspect":
            print(json.dumps({"queue": DEAD_QUEUE,
                              "messages": queue.declaration_result.message_count}))
            return
        async with AsyncConnectionPool(os.environ["FACTURAS_DATABASE_URL"], min_size=1,
                                       max_size=1, kwargs=connection_kwargs(),
                                       open=False) as pool:
            await pool.wait(timeout=10)
            outcomes = await replay_dead_letters(
                pool, queue, actor=args.actor, reason=args.reason, limit=args.limit,
                discard_invalid=args.discard_invalid)
            print(json.dumps(dict(outcomes)))


if __name__ == "__main__":
    asyncio.run(_cli())
