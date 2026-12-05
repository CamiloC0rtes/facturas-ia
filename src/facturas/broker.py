"""RabbitMQ topology and confirmed publication for job notifications."""
from __future__ import annotations

import json

QUEUE = "facturas.jobs.v1"
DEAD_QUEUE = "facturas.jobs.dead.v1"
EXCHANGE = "facturas.jobs"
DEAD_EXCHANGE = "facturas.jobs.dead"
ROUTING_KEY = "job.ready"


async def topology(channel):
    import aio_pika

    exchange = await channel.declare_exchange(EXCHANGE, aio_pika.ExchangeType.DIRECT, durable=True)
    dead = await channel.declare_exchange(DEAD_EXCHANGE, aio_pika.ExchangeType.DIRECT, durable=True)
    dead_queue = await channel.declare_queue(DEAD_QUEUE, durable=True,
                                           arguments={"x-queue-type": "quorum"})
    await dead_queue.bind(dead, routing_key=ROUTING_KEY)
    queue = await channel.declare_queue(
        QUEUE, durable=True,
        arguments={"x-queue-type": "quorum",
                   "x-dead-letter-exchange": DEAD_EXCHANGE,
                   "x-dead-letter-routing-key": ROUTING_KEY},
    )
    await queue.bind(exchange, routing_key=ROUTING_KEY)
    return exchange, queue


class ConfirmedPublisher:
    def __init__(self, exchange, timeout: float = 10):
        self.exchange = exchange
        self.timeout = timeout

    async def publish(self, event):
        import aio_pika
        from pamqp.commands import Basic

        body = json.dumps({
            "event_id": str(event.event_id),
            "tenant_id": str(event.tenant_id),
            "job_id": str(event.job_id),
            "event_type": event.event_type,
            "schema_version": event.schema_version,
        }, separators=(",", ":")).encode("utf-8")
        result = await self.exchange.publish(
            aio_pika.Message(body, content_type="application/json",
                             delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                             message_id=str(event.event_id)),
            routing_key=ROUTING_KEY, mandatory=True, timeout=self.timeout,
        )
        if not isinstance(result, Basic.Ack):
            raise RuntimeError("broker did not positively confirm publication")
