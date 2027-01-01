"""A refused token's 401 hint names its fault (wrong kind, expired) when the server can read the token."""

from datetime import timedelta

import pytest
from httpx import AsyncClient
from jose import jwt

from app.config import settings
from app.core import security

EMAIL = "faults@example.com"


async def _pair(client: AsyncClient) -> dict:
    await client.post("/auth/register", json={"email": EMAIL, "password": "pass1234", "full_name": "F"})
    resp = await client.post("/auth/token", data={"username": EMAIL, "password": "pass1234"})
    assert resp.status_code == 200
    return resp.json()


def _expired_refresh() -> str:
    claims = jwt.get_unverified_claims(security.create_refresh_token(EMAIL))
    claims["exp"] = claims["iat"] - 60
    return jwt.encode(claims, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


async def _hint(resp) -> str:
    assert resp.status_code == 401, resp.text
    body = resp.json()
    assert body["detail"] in {"Could not validate credentials", "Invalid or expired refresh token"}
    return body["hint"]


@pytest.mark.asyncio
async def test_bearer_faults_are_named(client: AsyncClient):
    pair = await _pair(client)

    async def me(token: str) -> str:
        return await _hint(await client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}))

    assert "is a refresh token, not an access token" in await me(pair["refresh_token"])
    assert "is a browser-session token" in await me(security.create_browser_session_token(EMAIL))
    hint = await me(security.create_access_token(EMAIL, timedelta(minutes=-5)))
    assert "This access token expired at " in hint and "POST /auth/refresh" in hint
    hint = await me("not-a-token")
    assert "neither an access token signed by aicid.net nor a live agent_secret" in hint
    assert "expired" not in hint


@pytest.mark.asyncio
async def test_refresh_faults_are_named(client: AsyncClient):
    pair = await _pair(client)

    async def refresh(token: str) -> str:
        return await _hint(await client.post("/auth/refresh", json={"refresh_token": token}))

    assert "is an access token, not a refresh token" in await refresh(pair["access_token"])
    hint = await refresh(_expired_refresh())
    assert "This refresh token expired at " in hint and "POST /auth/email/request" in hint
    assert "is a browser-session token" in await refresh(security.create_browser_session_token(EMAIL))
    assert "not a token signed by aicid.net" in await refresh("garbage")
    resp = await client.post("/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    assert resp.status_code == 200
