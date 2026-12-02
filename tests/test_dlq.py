"""Integration test proving a genuinely unprocessable ("poison") message lands in
the dead-letter queue instead of looping forever or vanishing silently -- the
Task 6 guarantee from the consumer side, independent of HTTP/the API entirely.

Requires the full stack running -- RabbitMQ in particular, with the order worker
having started at least once so order.created.queue and the orders.dlx/
order.created.dlq topology already exist:
    docker compose up -d --build

Run explicitly (excluded from the default `pytest` run):
    pytest -m integration -s tests/test_dlq.py
"""
import asyncio
import os

import aio_pika
import httpx
import pytest

from app.config import settings
from app.order_worker import DLQ_NAME, EXCHANGE_NAME, ROUTING_KEY

RABBITMQ_MANAGEMENT_URL = os.environ.get("FLASHCART_RABBITMQ_MANAGEMENT_URL", "http://localhost:15672")
POLL_TIMEOUT_SECONDS = 10
POLL_INTERVAL_SECONDS = 0.5


async def _dlq_message_count() -> int:
    async with httpx.AsyncClient(auth=(settings.rabbitmq_user, settings.rabbitmq_password)) as client:
        response = await client.get(f"{RABBITMQ_MANAGEMENT_URL}/api/queues/%2F/{DLQ_NAME}")
        return response.json()["messages"]


@pytest.mark.integration
async def test_malformed_message_lands_in_dead_letter_queue():
    before = await _dlq_message_count()

    connection = await aio_pika.connect_robust(settings.rabbitmq_url)
    async with connection:
        channel = await connection.channel()
        exchange = await channel.declare_exchange(EXCHANGE_NAME, aio_pika.ExchangeType.TOPIC, durable=True)
        # Deliberately not valid JSON -- fails at `json.loads`, which is outside
        # the retry loop by design, so this dead-letters on the very first attempt
        # rather than waiting through 3 retries first.
        await exchange.publish(
            aio_pika.Message(body=b"this is not valid json"),
            routing_key=ROUTING_KEY,
        )

    loop = asyncio.get_event_loop()
    deadline = loop.time() + POLL_TIMEOUT_SECONDS
    after = before
    while loop.time() < deadline:
        after = await _dlq_message_count()
        if after > before:
            break
        await asyncio.sleep(POLL_INTERVAL_SECONDS)

    assert after == before + 1, (
        f"expected the malformed message to land in {DLQ_NAME}; "
        f"message count went from {before} to {after}"
    )
