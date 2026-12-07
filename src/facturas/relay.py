"""Outbox relay. A crash after broker confirmation can cause redelivery."""
from __future__ import annotations

import asyncio
import logging
import os
import random

from .broker import ConfirmedPublisher, topology
from .outbox import OutboxRepository

logger = logging.getLogger(__name__)


class Relay:
    def __init__(self, repository, publisher, *, lease_seconds=60, publish_timeout=10):
        if publish_timeout <= 0 or lease_seconds <= publish_timeout + 5:
            raise ValueError("lease must exceed publication deadline")
        self.repository = repository
        self.publisher = publisher
        self.lease_seconds = lease_seconds
        self.publish_timeout = publish_timeout

    async def once(self) -> bool:
        events = await self.repository.claim(limit=1, lease_seconds=self.lease_seconds)
        if not events:
            return False
        event = events[0]
        try:
            async with asyncio.timeout(self.publish_timeout):
                await self.publisher.publish(event)
        except Exception as exc:
            # Do not log message contents, connection URLs or exception payloads.
            logger.warning("outbox publication failed: %s", type(exc).__name__)
            delay = random.uniform(.5, 1) * min(300, 2 ** min(event.attempts, 9))
            await self.repository.defer(event, delay)
        else:
            if not await self.repository.published(event):
                logger.warning("outbox confirmation arrived after claim expired")
        return True

    async def run(self, stop: asyncio.Event):
        while not stop.is_set():
            try:
                worked = await self.once()
            except Exception as exc:
                logger.warning("outbox relay iteration failed: %s", type(exc).__name__)
                worked = False
            if not worked:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=1)
                except TimeoutError:
                    pass


async def main():
    import aio_pika
    from psycopg_pool import AsyncConnectionPool
    from .runtime import shutdown_event

    stop = shutdown_event()
    from .db import connection_kwargs
    async with AsyncConnectionPool(os.environ["FACTURAS_DATABASE_URL"], min_size=1,
                                   max_size=2, timeout=5, kwargs=connection_kwargs(),
                                   open=False) as pool:
        await pool.wait(timeout=10)
        connection = await aio_pika.connect_robust(os.environ["FACTURAS_AMQP_URL"], timeout=10)
        async with connection:
            channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
            exchange, _ = await topology(channel)
            await Relay(OutboxRepository(pool), ConfirmedPublisher(exchange)).run(stop)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
