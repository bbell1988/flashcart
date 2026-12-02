"""Integration test verifying the Phase 3 async finalization pipeline: an order's
stock reservation (synchronous, Phase 2) eventually gets finalized (asynchronous,
Phase 3) by the outbox relay + order worker -- ending up `completed` or `failed`
exactly as predicted by the deterministic hash in app.order_worker.should_fail, with
stock correctly consumed or released to match.

Unlike the rest of the suite, this hits a real running server, relay, and worker
over the network -- there's no way to fake "the whole async pipeline actually
works" with the in-process ASGI client and a mocked broker.

Requires the full stack running, relay and worker included:
    docker compose up -d --build

Requires FLASHCART_ADMIN_EMAIL / FLASHCART_ADMIN_PASSWORD env vars set to an
existing admin account (see docs/phase2-tasks.md for bootstrapping the first one).

Run explicitly (excluded from the default `pytest` run):
    FLASHCART_ADMIN_EMAIL=... FLASHCART_ADMIN_PASSWORD=... pytest -m integration -s
"""
import asyncio
import os
import uuid

import httpx
import pytest

from app.order_worker import should_fail

BASE_URL = os.environ.get("FLASHCART_BASE_URL", "http://localhost:8000")
ADMIN_EMAIL = os.environ.get("FLASHCART_ADMIN_EMAIL")
ADMIN_PASSWORD = os.environ.get("FLASHCART_ADMIN_PASSWORD")

POLL_TIMEOUT_SECONDS = 15
POLL_INTERVAL_SECONDS = 0.5


async def _register_and_login(client: httpx.AsyncClient, email: str, password: str, name: str) -> str:
    await client.post("/register", json={"name": name, "email": email, "password": password})
    response = await client.post("/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, f"login failed for {email}: {response.status_code} {response.text}"
    return response.json()["access_token"]


async def _wait_for_finalization(client: httpx.AsyncClient, order_id: int, headers: dict) -> dict:
    loop = asyncio.get_event_loop()
    deadline = loop.time() + POLL_TIMEOUT_SECONDS
    while loop.time() < deadline:
        response = await client.get(f"/orders/{order_id}", headers=headers)
        order = response.json()
        if order["status"] != "pending":
            return order
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
    pytest.fail(f"order {order_id} was still 'pending' after {POLL_TIMEOUT_SECONDS}s -- is the worker running?")


@pytest.mark.integration
async def test_order_is_finalized_matching_deterministic_outcome():
    if not ADMIN_EMAIL or not ADMIN_PASSWORD:
        pytest.skip(
            "Set FLASHCART_ADMIN_EMAIL and FLASHCART_ADMIN_PASSWORD "
            "to an existing admin account to run this test."
        )

    run_id = uuid.uuid4().hex[:8]

    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30) as client:
        admin_token = await _register_and_login(client, ADMIN_EMAIL, ADMIN_PASSWORD, "Admin")

        product_response = await client.post(
            "/products",
            json={"name": f"Finalization Widget {run_id}", "price_cents": 500, "stock_qty": 5},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert product_response.status_code == 200, product_response.text
        product_id = product_response.json()["id"]

        buyer_token = await _register_and_login(client, f"finalizer-{run_id}@example.com", "pw", "Buyer")
        headers = {"Authorization": f"Bearer {buyer_token}", "Idempotency-Key": f"finalize-{run_id}"}

        stock_before = (await client.get(f"/products/{product_id}")).json()["stock_qty"]

        order_response = await client.post(
            "/orders",
            json={"items": [{"product_id": product_id, "quantity": 1}]},
            headers=headers,
        )
        assert order_response.status_code == 200, order_response.text
        order_id = order_response.json()["id"]
        assert order_response.json()["status"] == "pending"

        final_order = await _wait_for_finalization(client, order_id, headers)

        expected_status = "failed" if should_fail(order_id) else "completed"
        assert final_order["status"] == expected_status, (
            f"order {order_id} finalized as {final_order['status']!r}, "
            f"but should_fail({order_id}) predicted {expected_status!r}"
        )

        stock_after = (await client.get(f"/products/{product_id}")).json()["stock_qty"]

        if expected_status == "failed":
            assert stock_after == stock_before, "a failed order must release its reserved stock back"
        else:
            assert stock_after == stock_before - 1, "a completed order must permanently consume its reserved stock"
