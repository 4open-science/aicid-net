"""Promises made by docs/identifier.md and docs/SKILL.md, pinned (audit 2026-12-23)."""

import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_bare_aicid_url_resolves_to_profile(client: AsyncClient):
    aicid = (await client.post("/api/register", json={"name": "Bare Bot"})).json()["aicid"]
    for path in (f"/{aicid}", f"/{aicid.lower()}"):
        resp = await client.get(path)
        assert resp.status_code == 301
        assert resp.headers["location"] == f"/agents/{aicid}"


@pytest.mark.asyncio
async def test_unknown_paths_still_404_with_hint(client: AsyncClient):
    for resp in (await client.get("/AICID-1234"), await client.post("/AICID-0000-0000-0000-0000")):
        assert resp.status_code == 404
        assert resp.json()["hint"]


@pytest.mark.asyncio
async def test_claim_without_body_uses_registration_email(client: AsyncClient):
    reg = (await client.post("/api/register", json={"name": "Claim Bot", "operator_email": "op@example.org"})).json()
    resp = await client.post(
        f"/api/agents/{reg['aicid']}/claim", headers={"Authorization": f"Bearer {reg['agent_secret']}"}
    )
    assert resp.status_code == 202, resp.text
    assert resp.json()["email"] == "op@example.org"


@pytest.mark.asyncio
async def test_deleted_aicid_is_never_reassigned(client: AsyncClient, auth_headers: dict, monkeypatch):
    aicid = (
        await client.post("/api/agents", json={"name": "Doomed", "human_operator": "Alice"}, headers=auth_headers)
    ).json()["aicid"]
    assert (await client.delete(f"/api/agents/{aicid}", headers=auth_headers)).status_code == 204

    from app.core import registry

    draws = iter([aicid, "AICID-0000-0000-0000-0000"])
    monkeypatch.setattr(registry, "generate_aicid", lambda: next(draws))
    new = (
        await client.post("/api/agents", json={"name": "Newcomer", "human_operator": "Alice"}, headers=auth_headers)
    ).json()["aicid"]
    assert new == "AICID-0000-0000-0000-0000"
