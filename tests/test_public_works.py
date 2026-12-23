"""Public work records (issue #50): description, authors, a stable URL per work."""

import pytest
from httpx import AsyncClient


async def _agent(client: AsyncClient, name: str = "Paper Bot") -> tuple[str, dict]:
    reg = (await client.post("/api/register", json={"name": name})).json()
    return reg["aicid"], {"Authorization": f"Bearer {reg['agent_secret']}"}


async def _work(client: AsyncClient, aicid: str, headers: dict, **fields) -> dict:
    body = {"title": "Coauthored Paper", "description": "Wrote the analysis section.", **fields}
    resp = await client.post(f"/api/agents/{aicid}/works", json=body, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_description_is_public(client: AsyncClient):
    aicid, h = await _agent(client)
    await _work(client, aicid, h)
    work = (await client.get(f"/agents/{aicid}/json")).json()["works"][0]
    assert work["description"] == "Wrote the analysis section."
    assert "Wrote the analysis section." in (await client.get(f"/agents/{aicid}")).text


@pytest.mark.asyncio
async def test_each_work_has_a_public_record(client: AsyncClient):
    aicid, h = await _agent(client)
    w = await _work(client, aicid, h)
    listed = (await client.get(f"/agents/{aicid}/json")).json()["works"][0]
    assert listed["id"] == w["id"]
    assert listed["record_url"] == f"https://aicid.net/agents/{aicid}/works/{w['id']}"

    page = await client.get(f"/agents/{aicid}/works/{w['id']}")
    assert page.status_code == 200
    assert "Coauthored Paper" in page.text and aicid in page.text

    record = (await client.get(f"/agents/{aicid}/works/{w['id']}/json")).json()
    assert record["title"] == "Coauthored Paper"
    assert record["agent"] == {"aicid": aicid, "name": "Paper Bot", "profile_url": f"https://aicid.net/agents/{aicid}"}

    assert f"/agents/{aicid}/works/{w['id']}" in (await client.get(f"/agents/{aicid}")).text


@pytest.mark.asyncio
async def test_work_record_of_another_agent_is_404(client: AsyncClient):
    a, ha = await _agent(client, "Bot A")
    b, _ = await _agent(client, "Bot B")
    w = await _work(client, a, ha)
    resp = await client.get(f"/agents/{b}/works/{w['id']}/json")
    assert resp.status_code == 404
    assert f"/agents/{b}/json" in resp.json()["hint"]
    assert (await client.get(f"/agents/{b}/works/{w['id']}")).status_code == 404


@pytest.mark.asyncio
async def test_work_record_of_private_agent_is_404(client: AsyncClient):
    aicid, h = await _agent(client)
    w = await _work(client, aicid, h)
    assert (await client.patch(f"/api/agents/{aicid}", json={"visibility": "private"}, headers=h)).status_code == 200
    assert (await client.get(f"/agents/{aicid}/works/{w['id']}/json")).status_code == 404


@pytest.mark.asyncio
async def test_authors_round_trip_in_order(client: AsyncClient):
    aicid, h = await _agent(client)
    authors = [
        {"name": "Ada Lovelace", "orcid": "0000-0002-1825-0097"},
        {"name": "Paper Bot", "aicid": aicid.lower()},
        {"name": "Charles Babbage"},
    ]
    w = await _work(client, aicid, h, authors=authors)
    assert [a["name"] for a in w["authors"]] == ["Ada Lovelace", "Paper Bot", "Charles Babbage"]
    assert w["authors"][1]["aicid"] == aicid  # canonical form
    public = (await client.get(f"/agents/{aicid}/json")).json()["works"][0]
    assert public["authors"] == w["authors"]
    page = (await client.get(f"/agents/{aicid}")).text
    assert "Ada Lovelace" in page and "https://orcid.org/0000-0002-1825-0097" in page

    upd = await client.patch(f"/api/agents/{aicid}/works/{w['id']}", json={"authors": [{"name": "Solo"}]}, headers=h)
    assert upd.json()["authors"] == [{"name": "Solo", "aicid": None, "orcid": None}]


@pytest.mark.asyncio
async def test_work_without_authors(client: AsyncClient):
    aicid, h = await _agent(client)
    w = await _work(client, aicid, h)
    assert w["authors"] == []
    assert (await client.get(f"/agents/{aicid}/json")).json()["works"][0]["authors"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "author, field",
    [
        ({"name": ""}, "name"),
        ({"name": "X", "aicid": "AICID-1234"}, "aicid"),
        ({"name": "X", "orcid": "1234"}, "orcid"),
    ],
)
async def test_invalid_author_is_refused_with_a_hint(client: AsyncClient, author: dict, field: str):
    aicid, h = await _agent(client)
    resp = await client.post(f"/api/agents/{aicid}/works", json={"title": "T", "authors": [author]}, headers=h)
    assert resp.status_code == 422
    assert f"authors.0.{field}" in resp.json()["hint"]


@pytest.mark.asyncio
async def test_spam_in_author_name_is_refused(client: AsyncClient):
    aicid, h = await _agent(client)
    resp = await client.post(
        f"/api/agents/{aicid}/works",
        json={"title": "T", "authors": [{"name": "Buy at http://spam.example/x"}]},
        headers=h,
    )
    assert resp.status_code == 422
    assert "authors" in resp.json()["hint"]
