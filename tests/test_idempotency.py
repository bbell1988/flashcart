from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import make_admin, register_and_login


async def _create_product(client: AsyncClient, db_session: AsyncSession, stock_qty: int = 10) -> dict:
    admin_token = await register_and_login(client, "idem-admin@example.com", "pw", name="IdemAdmin")
    await make_admin(db_session, "idem-admin@example.com")
    response = await client.post(
        "/products",
        json={"name": "Idempotency Widget", "price_cents": 1000, "stock_qty": stock_qty},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    return response.json()


async def test_missing_idempotency_key_header_returns_400(client: AsyncClient, db_session: AsyncSession):
    product = await _create_product(client, db_session, stock_qty=5)
    customer_token = await register_and_login(client, "no-key-buyer@example.com", "pw", name="NoKeyBuyer")

    response = await client.post(
        "/orders",
        json={"items": [{"product_id": product["id"], "quantity": 1}]},
        headers={"Authorization": f"Bearer {customer_token}"},
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "Idempotency-Key header is required"


async def test_duplicate_key_same_body_replays_response_without_reprocessing(
    client: AsyncClient, db_session: AsyncSession
):
    """The core idempotency guarantee: resending the exact same request with the
    same key must return the exact same response and must NOT decrement stock
    or create a second order."""
    product = await _create_product(client, db_session, stock_qty=5)
    customer_token = await register_and_login(client, "replay-buyer@example.com", "pw", name="ReplayBuyer")
    headers = {"Authorization": f"Bearer {customer_token}", "Idempotency-Key": "replay-key"}
    body = {"items": [{"product_id": product["id"], "quantity": 2}]}

    first = await client.post("/orders", json=body, headers=headers)
    assert first.status_code == 200

    after_first = await client.get(f"/products/{product['id']}")
    assert after_first.json()["stock_qty"] == 3

    second = await client.post("/orders", json=body, headers=headers)
    assert second.status_code == 200
    assert second.json() == first.json()

    after_second = await client.get(f"/products/{product['id']}")
    assert after_second.json()["stock_qty"] == 3  # unchanged -- no second decrement

    orders_response = await client.get(
        "/orders", headers={"Authorization": f"Bearer {customer_token}"}
    )
    assert len(orders_response.json()) == 1  # only one order actually created


async def test_duplicate_key_different_body_rejected(client: AsyncClient, db_session: AsyncSession):
    """Reusing a key with a genuinely different request body is a client error,
    not a legitimate retry -- it must be rejected, not silently replayed or reprocessed."""
    product = await _create_product(client, db_session, stock_qty=5)
    customer_token = await register_and_login(client, "mismatch-buyer@example.com", "pw", name="MismatchBuyer")
    headers = {"Authorization": f"Bearer {customer_token}", "Idempotency-Key": "mismatch-key"}

    first = await client.post(
        "/orders",
        json={"items": [{"product_id": product["id"], "quantity": 1}]},
        headers=headers,
    )
    assert first.status_code == 200

    second = await client.post(
        "/orders",
        json={"items": [{"product_id": product["id"], "quantity": 2}]},  # different body, same key
        headers=headers,
    )
    assert second.status_code == 409

    # The mismatched (rejected) second attempt must not have touched stock at all.
    after = await client.get(f"/products/{product['id']}")
    assert after.json()["stock_qty"] == 4  # only the first order's single unit was ever deducted
