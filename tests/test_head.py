import pytest
from httpx import AsyncClient


@pytest.mark.parametrize("path", ["/", "/SKILL.md", "/llms.txt", "/docs/identifier", "/api/version", "/openapi.json"])
async def test_head_answers_like_get_without_body(client: AsyncClient, path: str):
    get = await client.get(path)
    head = await client.head(path)
    assert get.status_code == 200
    assert head.status_code == 200
    assert head.content == b""
    assert head.headers["content-type"] == get.headers["content-type"]
    assert head.headers.get("content-length") == get.headers.get("content-length")


async def test_head_on_missing_profile_is_404_like_get(client: AsyncClient):
    path = "/agents/AICID-0000-0000-0000-0000"
    assert (await client.get(path)).status_code == 404
    head = await client.head(path)
    assert head.status_code == 404
    assert head.content == b""


async def test_head_on_post_only_route_is_405_like_get(client: AsyncClient):
    get = await client.get("/api/register")
    head = await client.head("/api/register")
    assert head.status_code == get.status_code == 405
