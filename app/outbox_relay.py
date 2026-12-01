import asyncio
import logging

import aio_pika
from sqlalchemy import select, update, func

from app.config import settings
from app.database import async_session_factory
from app.models import Outbox

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("outbox_relay")

EXCHANGE_NAME = "orders"
POLL_INTERVAL_SECONDS = 2
BATCH_SIZE = 20


async def relay_once(channel: aio_pika.abc.AbstractChannel, exchange: aio_pika.abc.AbstractExchange) -> int:
    async with async_session_factory() as session:
        result = await session.execute(
            select(Outbox)
            .where(Outbox.published_at.is_(None))
            .order_by(Outbox.id)
            .limit(BATCH_SIZE)
        )
        rows = result.scalars().all()

        for row in rows:
            message = aio_pika.Message(
                body=row.payload.encode(),
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            )
            await exchange.publish(message, routing_key=row.event_type)

            await session.execute(
                update(Outbox).where(Outbox.id == row.id).values(published_at=func.now())
            )
        await session.commit()
        return len(rows)


async def main() -> None:
    connection = await aio_pika.connect_robust(settings.rabbitmq_url)
    async with connection:
        channel = await connection.channel()
        exchange = await channel.declare_exchange(EXCHANGE_NAME, aio_pika.ExchangeType.TOPIC, durable=True)

        logger.info("Outbox relay started, polling every %ss", POLL_INTERVAL_SECONDS)
        while True:
            published = await relay_once(channel, exchange)
            if published:
                logger.info("Relayed %d outbox row(s)", published)
            await asyncio.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    asyncio.run(main())