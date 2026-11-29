from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import make_admin, register_and_login


async def test_admin_can_promote_another_user(client: AsyncClient, db_session: AsyncSession):
    admin_token = await register_and_login(client, "role-admin@example.com", "pw", name="RoleAdmin")
    await make_admin(db_session, "role-admin@example.com")

    register_response = await client.post(
        "/register",
        json={"name": "Future Admin", "email": "future-admin@example.com", "password": "pw"},
    )
    target_id = register_response.json()["id"]

    response = await client.patch(
        f"/users/{target_id}/role",
        json={"role": "admin"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200
    assert response.json()["role"] == "admin"


async def test_non_admin_cannot_promote(client: AsyncClient):
    customer_token = await register_and_login(client, "plain@example.com", "pw", name="Plain")
    register_response = await client.post(
        "/register",
        json={"name": "Target", "email": "target@example.com", "password": "pw"},
    )
    target_id = register_response.json()["id"]

    response = await client.patch(
        f"/users/{target_id}/role",
        json={"role": "admin"},
        headers={"Authorization": f"Bearer {customer_token}"},
    )
    assert response.status_code == 403


async def test_admin_cannot_change_own_role(client: AsyncClient, db_session: AsyncSession):
    admin_token = await register_and_login(client, "solo-admin@example.com", "pw", name="SoloAdmin")
    await make_admin(db_session, "solo-admin@example.com")

    me = await client.get("/me", headers={"Authorization": f"Bearer {admin_token}"})
    own_id = me.json()["id"]

    response = await client.patch(
        f"/users/{own_id}/role",
        json={"role": "customer"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 400


async def test_promote_nonexistent_user_returns_404(client: AsyncClient, db_session: AsyncSession):
    admin_token = await register_and_login(client, "another-admin@example.com", "pw", name="AnotherAdmin")
    await make_admin(db_session, "another-admin@example.com")

    response = await client.patch(
        "/users/999999/role",
        json={"role": "admin"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 404


async def test_invalid_role_value_rejected(client: AsyncClient, db_session: AsyncSession):
    admin_token = await register_and_login(client, "validator-admin@example.com", "pw", name="ValidatorAdmin")
    await make_admin(db_session, "validator-admin@example.com")

    register_response = await client.post(
        "/register",
        json={"name": "Target", "email": "target2@example.com", "password": "pw"},
    )
    target_id = register_response.json()["id"]

    response = await client.patch(
        f"/users/{target_id}/role",
        json={"role": "superuser"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 422
