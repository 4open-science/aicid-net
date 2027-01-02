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


@pytest.mark.asyncio
async def test_unknown_query_parameter_is_named(client: AsyncClient):
    resp = await client.get("/search?query=robot&limit=5&query=again&utm_source=x")
    assert resp.status_code == 200
    assert resp.headers["x-ignored-query-params"] == "query, utm_source"
    hint = resp.headers["x-ignored-query-params-hint"]
    assert hint.startswith("GET /search does not read these query parameters")
    assert "Accepted query parameters: q, agent_type, organization, base_model, limit, offset" in hint


@pytest.mark.asyncio
async def test_query_parameters_known_absent_and_refused(client: AsyncClient):
    ok = await client.get("/search?q=robot&limit=5")
    assert "x-ignored-query-params" not in ok.headers
    assert "x-ignored-query-params" not in (await client.get("/search")).headers
    # named whatever the status, and on routes that read no query parameter
    refused = await client.get("/api/agents?__probe__=1")
    assert refused.status_code == 401 and refused.headers["x-ignored-query-params"] == "__probe__"
    assert "It reads no query parameter" in refused.headers["x-ignored-query-params-hint"]
    missing = await client.get("/agents/AICID-0000-0000-0000-0000?page=2")
    assert missing.headers["x-ignored-query-params"] == "page"
    # a path no route serves names nothing; header-unsafe names are masked
    assert "x-ignored-query-params" not in (await client.get("/nowhere?x=1")).headers
    odd = await client.get("/api/version?bad%0Akey=1")
    assert odd.headers["x-ignored-query-params"] == "bad?key"
    head = await client.head("/search?query=robot")
    assert head.headers["x-ignored-query-params"] == "query"
