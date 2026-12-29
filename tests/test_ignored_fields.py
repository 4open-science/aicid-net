import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_unknown_field_is_named_and_request_still_succeeds(client: AsyncClient, auth_headers: dict):
    resp = await client.post(
        "/api/agents",
        json={"name": "Bot", "human_operator": "Alice", "agent_name": "Typo", "orcd": "x"},
        headers=auth_headers,
    )
    assert resp.status_code == 201
    assert resp.headers["x-ignored-fields"] == "agent_name, orcd"
    hint = resp.headers["x-ignored-fields-hint"]
    assert "AgentCreate" in hint and "human_operator" in hint and "/openapi.json" in hint


@pytest.mark.asyncio
async def test_nested_unknown_field_is_named(client: AsyncClient, auth_headers: dict):
    aicid = (await client.post("/api/agents", json={"name": "B", "human_operator": "A"}, headers=auth_headers)).json()[
        "aicid"
    ]
    resp = await client.post(
        f"/api/agents/{aicid}/works",
        json={"title": "T", "authors": [{"name": "X", "affiliation": "KTH"}, {"name": "Y", "affiliation": "Z"}]},
        headers=auth_headers,
    )
    assert resp.status_code == 201
    assert resp.headers["x-ignored-fields"] == "authors[].affiliation"


@pytest.mark.asyncio
async def test_known_fields_and_refusals(client: AsyncClient, auth_headers: dict):
    ok = await client.post("/api/agents", json={"name": "Bot", "human_operator": "Alice"}, headers=auth_headers)
    assert "x-ignored-fields" not in ok.headers
    # named before authentication refuses, so the agent learns both at once
    refused = await client.post("/api/agents", json={"__probe__": 1})
    assert refused.status_code == 401 and refused.headers["x-ignored-fields"] == "__probe__"
    # header-unsafe key names are masked, a non-object body names nothing
    odd = await client.post("/api/register", json={"bad\nkey": 1})
    assert odd.headers["x-ignored-fields"] == "bad?key"
    assert "x-ignored-fields" not in (await client.post("/api/register", json="x")).headers
