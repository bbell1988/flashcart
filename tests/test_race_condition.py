"""Integration test guarding against a regression of the Phase 2 concurrency fix:
two simultaneous orders against a single unit of stock must never both succeed.

Unlike the rest of the suite, this hits a real running server over the network
instead of the in-process ASGI client with a shared, savepoint-isolated session
(see `tests/conftest.py`). That shared-session pattern gives every other test
clean isolation, but it also means two "concurrent" requests in that harness
would serialize through one connection -- which would prove nothing here. A
real race requires real, independent connections, which means a real server.

Requires:
    - The API and its database running (e.g. `docker compose up -d --build`).
    - FLASHCART_ADMIN_EMAIL / FLASHCART_ADMIN_PASSWORD env vars set to an
      existing admin account (there is currently no API-only way to bootstrap
      the first admin -- see docs/phase2-tasks.md).

Run explicitly (excluded from the default `pytest` run):
    FLASHCART_ADMIN_EMAIL=... FLASHCART_ADMIN_PASSWORD=... pytest -m integration -s
"""
import asyncio
import os
import uuid

import httpx
import pytest

BASE_URL = os.environ.get("FLASHCART_BASE_URL", "http://localhost:8000")
ADMIN_EMAIL = os.environ.get("FLASHCART_ADMIN_EMAIL")
ADMIN_PASSWORD = os.environ.get("FLASHCART_ADMIN_PASSWORD")


async def _register_and_login(client: httpx.AsyncClient, email: str, password: str, name: str) -> str:
    await client.post("/register", json={"name": name, "email": email, "password": password})
    response = await client.post("/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, f"login failed for {email}: {response.status_code} {response.text}"
    return response.json()["access_token"]


@pytest.mark.integration
async def test_concurrent_orders_do_not_oversell_stock():
    if not ADMIN_EMAIL or not ADMIN_PASSWORD:
        pytest.skip(
            "Set FLASHCART_ADMIN_EMAIL and FLASHCART_ADMIN_PASSWORD "
            "to an existing admin account to run this test."
        )

    run_id = uuid.uuid4().hex[:8]

    async with httpx.AsyncClient(base_url=BASE_URL) as client:
        admin_token = await _register_and_login(client, ADMIN_EMAIL, ADMIN_PASSWORD, "Admin")

        product_response = await client.post(
            "/products",
            json={"name": f"Race Widget {run_id}", "price_cents": 500, "stock_qty": 1},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert product_response.status_code == 200, product_response.text
        product_id = product_response.json()["id"]

        buyer_token = await _register_and_login(
            client, f"racer-{run_id}@example.com", "pw", "Racer"
        )
        order_body = {"items": [{"product_id": product_id, "quantity": 1}]}
        auth_header = {"Authorization": f"Bearer {buyer_token}"}

        # Two genuinely distinct order attempts need two distinct idempotency keys --
        # reusing one key here would make the second request a replay instead of a
        # real race, defeating the point of this test.
        response_a, response_b = await asyncio.gather(
            client.post(
                "/orders", json=order_body,
                headers={**auth_header, "Idempotency-Key": f"race-{run_id}-a"},
            ),
            client.post(
                "/orders", json=order_body,
                headers={**auth_header, "Idempotency-Key": f"race-{run_id}-b"},
            ),
        )

        statuses = sorted([response_a.status_code, response_b.status_code])

        final_product = await client.get(f"/products/{product_id}")
        final_stock_qty = final_product.json()["stock_qty"]

        # Correct behavior: exactly one order wins (200), the other loses the
        # race cleanly (4xx), and stock never goes negative.
        assert statuses[0] == 200, f"expected exactly one winner, got: {statuses}"
        assert statuses[1] in (400, 409), f"expected the loser to get a clean 4xx, got: {statuses}"
        assert final_stock_qty == 0, f"stock_qty went negative or wasn't decremented: {final_stock_qty}"
