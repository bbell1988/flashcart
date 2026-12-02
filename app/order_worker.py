import asyncio
import hashlib
import json
import logging

import aio_pika
from sqlalchemy import select, update

from app.config import settings
from app.database import async_session_factory
from app.models import Order, OrderItem, Product

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("order_worker")

EXCHANGE_NAME = "orders"
QUEUE_NAME = "order.created.queue"
ROUTING_KEY = "order.created"
DLX_EXCHANGE_NAME = "orders.dlx"
DLQ_NAME = "order.created.dlq"

FAILURE_THRESHOLD = 20  # ~20% of orders simulate a declined payment
MAX_STOCK_RELEASE_RETRIES = 3

MAX_PROCESSING_RETRIES = 3
RETRY_BACKOFF_SECONDS = 1


def should_fail(order_id: int) -> bool:
    """Deterministic stand-in for a real payment/fulfillment decision — same
    order id always produces the same outcome, so tests can assert on it."""
    digest = hashlib.sha256(str(order_id).encode()).hexdigest()
    return int(digest, 16) % 100 < FAILURE_THRESHOLD


async def release_stock(session, order_id: int) -> None:
    items_result = await session.execute(select(OrderItem).where(OrderItem.order_id == order_id))
    items = items_result.scalars().all()

    for item in items:
        for attempt in range(MAX_STOCK_RELEASE_RETRIES):
            product_result = await session.execute(select(Product).where(Product.id == item.product_id))
            product = product_result.scalar_one()

            result = await session.execute(
                update(Product)
                .where(Product.id == item.product_id, Product.version == product.version)
                .values(stock_qty=Product.stock_qty + item.quantity, version=Product.version + 1)
                .returning(Product.id)
            )
            if result.scalar_one_or_none() is not None:
                break
        else:
            raise RuntimeError(
                f"Could not release stock for product {item.product_id} after {MAX_STOCK_RELEASE_RETRIES} attempts"
            )


async def finalize_order(order_id: int) -> None:
    async with async_session_factory() as session:
        outcome_status = "failed" if should_fail(order_id) else "completed"

        result = await session.execute(
            update(Order)
            .where(Order.id == order_id, Order.status == "pending")
            .values(status=outcome_status)
            .returning(Order.id)
        )
        if result.scalar_one_or_none() is None:
            logger.info("Order %s already finalized (or missing) — skipping", order_id)
            return

        if outcome_status == "failed":
            await release_stock(session, order_id)

        await session.commit()
        logger.info("Order %s finalized as %s", order_id, outcome_status)


async def handle_message(message: aio_pika.abc.AbstractIncomingMessage) -> None:
    async with message.process(requeue=False):
        payload = json.loads(message.body.decode())
        order_id = payload["order_id"]

        for attempt in range(1, MAX_PROCESSING_RETRIES + 1):
            try:
                await finalize_order(order_id)
                return
            except Exception:
                logger.exception(
                    "Error finalizing order %s (attempt %d/%d)",
                    order_id, attempt, MAX_PROCESSING_RETRIES,
                )
                if attempt == MAX_PROCESSING_RETRIES:
                    raise
                await asyncio.sleep(RETRY_BACKOFF_SECONDS * attempt)


async def main() -> None:
    connection = await aio_pika.connect_robust(settings.rabbitmq_url)
    async with connection:
        channel = await connection.channel()
        await channel.set_qos(prefetch_count=1)

        orders_exchange = await channel.declare_exchange(EXCHANGE_NAME, aio_pika.ExchangeType.TOPIC, durable=True)
        dlx_exchange = await channel.declare_exchange(DLX_EXCHANGE_NAME, aio_pika.ExchangeType.FANOUT, durable=True)

        dlq = await channel.declare_queue(DLQ_NAME, durable=True)
        await dlq.bind(dlx_exchange)

        queue = await channel.declare_queue(
            QUEUE_NAME,
            durable=True,
            arguments={"x-dead-letter-exchange": DLX_EXCHANGE_NAME},
        )
        await queue.bind(orders_exchange, routing_key=ROUTING_KEY)

        logger.info("Order worker started, consuming %s", QUEUE_NAME)
        await queue.consume(handle_message)
        await asyncio.Future()  # run forever


if __name__ == "__main__":
    asyncio.run(main())