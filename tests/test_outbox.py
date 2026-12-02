"""Tests for the Phase 3 outbox write in `place_order` -- confirms the "an event
should fire" fact is as atomic as every other row written for a new order, using
the existing in-process, savepoint-isolated test harness (no live RabbitMQ needed --
whether a row is written atomically with the order is a pure Postgres question).
"""
import json

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Outbox
from tests.conftest import make_admin, register_and_login


async def _create_product(client: AsyncClient, db_session: AsyncSession, stock_qty: int = 10) -> dict:
    admin_token = await register_and_login(client, "outbox-admin@example.com", "pw", name="Admin")
    await make_admin(db_session, "outbox-admin@example.com")
    response = await client.post(
        "/products",
        json={"name": "Outbox Widget", "price_cents": 1000, "stock_qty": stock_qty},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    return response.json()


async def test_place_order_writes_outbox_row_atomically(client: AsyncClient, db_session: AsyncSession):
    product = await _create_product(client, db_session, stock_qty=10)
    customer_token = await register_and_login(client, "outbox-buyer@example.com", "pw", name="Buyer")

    response = await client.post(
        "/orders",
        json={"items": [{"product_id": product["id"], "quantity": 2}]},
        headers={"Authorization": f"Bearer {customer_token}", "Idempotency-Key": "outbox-happy-path"},
    )
    assert response.status_code == 200
    order_id = response.json()["id"]

    result = await db_session.execute(select(Outbox).where(Outbox.aggregate_id == order_id))
    rows = result.scalars().all()

    assert len(rows) == 1, f"expected exactly one outbox row for order {order_id}, got {len(rows)}"
    row = rows[0]
    assert row.aggregate_type == "order"
    assert row.event_type == "order.created"
    assert json.loads(row.payload) == {"order_id": order_id}
    assert row.published_at is None


async def test_failed_order_placement_writes_no_outbox_row(client: AsyncClient, db_session: AsyncSession):
    """Insufficient stock means no order is ever created -- and per the outbox
    pattern, no order means no event either. This is the atomicity guarantee from
    the other direction: you can't get one without the other."""
    product = await _create_product(client, db_session, stock_qty=1)
    customer_token = await register_and_login(client, "outbox-buyer2@example.com", "pw", name="Buyer2")

    before = len((await db_session.execute(select(Outbox))).scalars().all())

    response = await client.post(
        "/orders",
        json={"items": [{"product_id": product["id"], "quantity": 999}]},
        headers={"Authorization": f"Bearer {customer_token}", "Idempotency-Key": "outbox-failed-path"},
    )
    assert response.status_code == 400

    after = len((await db_session.execute(select(Outbox))).scalars().all())
    assert after == before, "a failed order placement must not write an outbox row"


async def test_idempotent_replay_does_not_duplicate_outbox_row(client: AsyncClient, db_session: AsyncSession):
    """Retrying the same logical order (same Idempotency-Key) must produce exactly
    one outbox event, not one per HTTP attempt -- otherwise a client retry would
    cause the order to be "finalized" twice downstream."""
    product = await _create_product(client, db_session, stock_qty=10)
    customer_token = await register_and_login(client, "outbox-buyer3@example.com", "pw", name="Buyer3")

    headers = {"Authorization": f"Bearer {customer_token}", "Idempotency-Key": "outbox-replay-key"}
    body = {"items": [{"product_id": product["id"], "quantity": 1}]}

    first = await client.post("/orders", json=body, headers=headers)
    second = await client.post("/orders", json=body, headers=headers)

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["id"] == second.json()["id"], "a replay should return the same order, not create a new one"

    order_id = first.json()["id"]
    result = await db_session.execute(select(Outbox).where(Outbox.aggregate_id == order_id))
    rows = result.scalars().all()
    assert len(rows) == 1, f"expected exactly one outbox row even after a replay, got {len(rows)}"
