"""The OAuth consent form refuses accounts that have no password with a 401 and a hint, not a 500."""

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User

REDIRECT = "https://client.example/cb"


async def _consent(client: AsyncClient, auth_headers: dict, email: str, password: str):
    created = await client.post(
        "/oauth/clients", json={"name": "c", "redirect_uris": REDIRECT}, headers=auth_headers
    )
    form = {
        "response_type": "code",
        "client_id": created.json()["client_id"],
        "redirect_uri": REDIRECT,
        "email": email,
        "password": password,
    }
    return await client.post("/oauth/authorize", data=form)


async def test_passwordless_account_gets_401_with_hint(client: AsyncClient, auth_headers: dict, db_session: AsyncSession):
    db_session.add(User(email="nopass@example.com", full_name="No Pass", hashed_password=None))
    await db_session.commit()
    resp = await _consent(client, auth_headers, "nopass@example.com", "anything")
    assert resp.status_code == 401
    assert "POST /auth/email/request" in resp.json()["hint"]


async def test_wrong_password_gets_401(client: AsyncClient, auth_headers: dict):
    resp = await _consent(client, auth_headers, "test@example.com", "wrong")
    assert resp.status_code == 401 and resp.json()["hint"]


async def test_right_password_redirects_with_code(client: AsyncClient, auth_headers: dict):
    resp = await _consent(client, auth_headers, "test@example.com", "secret123")
    assert resp.status_code in (302, 303) and "code=" in resp.headers["location"]
