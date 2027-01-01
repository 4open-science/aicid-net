"""A paper's DOI or URL becomes the fields of a work (issue #42). Resolver answers are trimmed recordings."""

import re

import httpx
import pytest
from httpx import AsyncClient

from app.config import settings
from app.core import paper_metadata
from app.core.paper_metadata import find_doi
from app.core.security import create_browser_session_token
from app.routers import works

DOI = "10.1145/3510003.3510040"
ARXIV = "10.48550/arXiv.2403.17927"
CROSSREF = {
    "message": {
        "title": ["Trust <i>enhancement</i> issues in program repair &amp; more"],
        "type": "proceedings-article",
        "container-title": ["Proceedings of the 44th International Conference on Software Engineering"],
        "published": {"date-parts": [[2022, 5, 21]]},
        "author": [
            {"given": "Yannic", "family": "Noller", "ORCID": "http://orcid.org/0000-0002-1825-0097"},
            {"given": "Ridwan", "family": "Shariffdeen", "ORCID": "not-an-orcid"},
        ],
    }
}
DATACITE = {
    "data": {
        "attributes": {
            "titles": [{"title": "MAGIS"}],
            "types": {"resourceTypeGeneral": "Preprint"},
            "dates": [
                {"date": "2024-06-27T12:40:12Z", "dateType": "Submitted"},
                {"date": "2024-03-26T17:57:57Z", "dateType": "Submitted"},
                {"date": "2024", "dateType": "Issued"},
            ],
            "container": {},
            "creators": [{"name": "Tao, Wei", "givenName": "Wei", "familyName": "Tao", "nameIdentifiers": []}],
        }
    }
}
BOT_CHECK = [{"itemType": "webpage", "title": "Verifying your browser | OpenReview", "url": "https://openreview.net/"}]


@pytest.fixture(autouse=True)
def resolvers(monkeypatch):
    """Answers by URL prefix; anything else is a 404. Returns the requests made."""
    answers: dict[str, httpx.Response] = {
        paper_metadata.CROSSREF + DOI: httpx.Response(200, json=CROSSREF),
        paper_metadata.DATACITE + ARXIV: httpx.Response(200, json=DATACITE),
    }
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return answers.get(str(request.url), httpx.Response(404, json={}))

    monkeypatch.setattr(paper_metadata, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    works._limiter.storage.reset()
    return answers, seen


async def _agent(client: AsyncClient) -> tuple[str, dict]:
    reg = (await client.post("/api/register", json={"name": "Paper Bot"})).json()
    return reg["aicid"], {"Authorization": f"Bearer {reg['agent_secret']}"}


async def _resolve(client, source):
    aicid, headers = await _agent(client)
    return await client.post(f"/api/agents/{aicid}/works/resolve", json={"source": source}, headers=headers)


@pytest.mark.parametrize(
    "source,doi",
    [
        (DOI, DOI),
        (f"doi:{DOI}", DOI),
        (f"https://doi.org/{DOI}", DOI),
        ("https://doi.org/10.1000/a%2Fb", "10.1000/a/b"),
        (f"https://dl.acm.org/doi/pdf/{DOI}?download=true", DOI),
        ("https://link.springer.com/content/pdf/10.1007/s10664-020-09920-w.pdf", "10.1007/s10664-020-09920-w"),
        ("https://arxiv.org/abs/2403.17927", ARXIV),
        ("https://arxiv.org/pdf/2403.17927v2.pdf", ARXIV),
        ("https://example.org/paper?id=10.1145/1", None),
        ("a paper I read", None),
        ("", None),
    ],
)
def test_find_doi(source, doi):
    assert find_doi(source) == doi


@pytest.mark.asyncio
async def test_crossref_answer_can_be_saved_as_is(client: AsyncClient):
    aicid, headers = await _agent(client)
    url = f"/api/agents/{aicid}/works"
    found = await client.post(url + "/resolve", json={"source": f"https://doi.org/{DOI}"}, headers=headers)
    assert found.status_code == 200, found.text
    work = found.json()
    assert work["title"] == "Trust enhancement issues in program repair & more"
    assert (work["doi"], work["work_type"], work["published_date"]) == (DOI, "conference-paper", "2022-05-21")
    assert work["journal"].startswith("Proceedings of the 44th") and work["url"] == f"https://doi.org/{DOI}"
    assert [(a["name"], a["orcid"]) for a in work["authors"]] == [
        ("Yannic Noller", "https://orcid.org/0000-0002-1825-0097"),
        ("Ridwan Shariffdeen", None),
    ]
    assert (await client.get(url, headers=headers)).json() == []  # nothing saved yet
    saved = await client.post(url, json=work, headers=headers)
    assert saved.status_code == 201, saved.text
    assert saved.json()["title"] == work["title"]


@pytest.mark.asyncio
async def test_arxiv_url_uses_datacite_and_its_first_version_date(client: AsyncClient):
    work = (await _resolve(client, "https://arxiv.org/abs/2403.17927")).json()
    assert (work["title"], work["work_type"], work["published_date"]) == ("MAGIS", "preprint", "2024-03-26")
    assert work["authors"][0]["name"] == "Wei Tao"


@pytest.mark.asyncio
async def test_overloaded_datacite_falls_back_to_citoid_without_its_version_date(client: AsyncClient, resolvers):
    answers, _ = resolvers
    answers[paper_metadata.DATACITE + ARXIV] = httpx.Response(503, text="queue full")
    assert (await _resolve(client, ARXIV)).status_code == 502  # not a 404: DataCite was never heard
    item = {"itemType": "preprint", "title": "MAGIS", "date": "2024-06-27", "creators": []}
    answers[paper_metadata.CITOID + "https%3A%2F%2Farxiv.org%2Fabs%2F2403.17927"] = httpx.Response(200, json=[item])
    work = (await _resolve(client, ARXIV)).json()
    assert (work["title"], work["doi"], work["published_date"]) == ("MAGIS", ARXIV, None)


@pytest.mark.asyncio
async def test_year_only_date_stays_empty(client: AsyncClient, resolvers):
    message = {**CROSSREF["message"], "published": {"date-parts": [[2022]]}}
    resolvers[0][paper_metadata.CROSSREF + DOI] = httpx.Response(200, json={"message": message})
    assert (await _resolve(client, DOI)).json()["published_date"] is None


@pytest.mark.asyncio
async def test_url_goes_to_citoid_as_data_and_a_bot_check_is_not_a_paper(client: AsyncClient, resolvers):
    answers, seen = resolvers
    page = "https://openreview.net/forum?id=x"
    answers[paper_metadata.CITOID + "https%3A%2F%2Fopenreview.net%2Fforum%3Fid%3Dx"] = httpx.Response(
        200, json=BOT_CHECK
    )
    refused = await _resolve(client, page)
    assert refused.status_code == 404
    assert "no paper on that page" in refused.json()["hint"] and "{aicid}" not in refused.json()["hint"]
    assert len(seen) == 1 and seen[0].startswith(paper_metadata.CITOID)


@pytest.mark.asyncio
async def test_citoid_item_with_a_doi_takes_the_registry_record(client: AsyncClient, resolvers):
    answers, _ = resolvers
    item = {"itemType": "conferencePaper", "title": "Trust", "DOI": DOI, "creators": []}
    answers[paper_metadata.CITOID + "https%3A%2F%2Flab.example.org%2Ftrust"] = httpx.Response(200, json=[item])
    assert len((await _resolve(client, "https://lab.example.org/trust")).json()["authors"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["a paper I read", "ftp://example.org/x", "javascript:alert(1)"])
async def test_other_text_is_refused_without_a_lookup(client: AsyncClient, resolvers, source):
    refused = await _resolve(client, source)
    assert refused.status_code == 422 and source in refused.json()["hint"]
    assert resolvers[1] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["10.1000/../../members", "https://example.org/10.1000/%2e%2e/x"])
async def test_doi_cannot_climb_out_of_the_resolver_path(client: AsyncClient, resolvers, source):
    assert (await _resolve(client, source)).status_code == 404
    assert all(url.startswith(paper_metadata.CITOID) for url in resolvers[1])


@pytest.mark.asyncio
async def test_unknown_doi_and_resolver_failure(client: AsyncClient, resolvers):
    unknown = await _resolve(client, "10.9999/none")
    assert unknown.status_code == 404 and "10.9999/none" in unknown.json()["hint"]
    for broken in (
        httpx.Response(503),
        httpx.Response(302, headers={"Location": "http://localhost/"}),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json={"message": None}),
    ):
        resolvers[0][paper_metadata.CROSSREF + DOI] = broken
        failed = await _resolve(client, DOI)
        assert failed.status_code == 502 and "retry" in failed.json()["hint"]
    assert not any("localhost" in url for url in resolvers[1])


@pytest.mark.asyncio
async def test_lookup_needs_the_agents_owner_and_is_rate_limited(client: AsyncClient):
    aicid, headers = await _agent(client)
    url = f"/api/agents/{aicid}/works/resolve"
    assert (await client.post(url, json={"source": DOI})).status_code == 401
    _, other = await _agent(client)
    assert (await client.post(url, json={"source": DOI}, headers=other)).status_code == 403
    codes = [(await client.post(url, json={"source": DOI}, headers=headers)).status_code for _ in range(11)]
    assert codes == [200] * 10 + [429]


async def _browser(client: AsyncClient, auth_headers: dict) -> tuple[str, str]:
    body = {"name": "Browser Bot", "human_operator": "Test User"}
    aicid = (await client.post("/api/agents", json=body, headers=auth_headers)).json()["aicid"]
    client.cookies.set(settings.SESSION_COOKIE_NAME, create_browser_session_token("test@example.com"))
    assert f"/manage/agents/{aicid}/works/new" in (await client.get("/manage")).text
    html = (await client.get(f"/manage/agents/{aicid}/works/new")).text
    return f"/manage/agents/{aicid}/works", re.search(r'name="csrf" value="([0-9a-f]+)"', html)[1]


def _values(html: str) -> dict[str, str]:
    from html import unescape

    fields = dict(re.findall(r'<input id="(\w+)"[^>]* value="([^"]*)"', html))
    fields |= dict(re.findall(r'<textarea id="(\w+)"[^>]*>([^<]*)</textarea>', html))
    return {k: unescape(v) for k, v in fields.items() if k != "source"}


@pytest.mark.asyncio
async def test_browser_lookup_then_save_shows_on_the_profile(client: AsyncClient, auth_headers: dict):
    base, csrf = await _browser(client, auth_headers)
    page = await client.post(base + "/resolve", data={"csrf": csrf, "source": DOI})
    assert page.status_code == 200 and "Nothing is saved yet" in page.text
    values = _values(page.text)
    assert values["authors"] == "Yannic Noller (0000-0002-1825-0097)\nRidwan Shariffdeen"
    saved = await client.post(base, data={"csrf": csrf, **values, "title": "Edited title"})
    assert saved.status_code == 303, saved.text
    profile = (await client.get(base.removeprefix("/manage").removesuffix("/works") + "/json")).json()
    work = profile["works"][0]
    assert (work["title"], work["doi"], work["published_date"]) == ("Edited title", DOI, "2022-05-21")
    assert work["authors"][0]["orcid"] == "https://orcid.org/0000-0002-1825-0097"


@pytest.mark.asyncio
async def test_browser_errors_keep_what_was_typed(client: AsyncClient, auth_headers: dict):
    base, csrf = await _browser(client, auth_headers)
    missing = await client.post(base + "/resolve", data={"csrf": csrf, "source": "10.9999/none"})
    assert missing.status_code == 404 and "by hand below" in missing.text and "10.9999/none" in missing.text
    good = {"csrf": csrf, "title": "Kept title"}
    for bad, label in (
        ({"published_date": "soon"}, "Published date:"),
        ({"url": "javascript:alert(1)"}, "URL:"),
        ({"authors": "Ann\nBob (0000-0002-1825-0098)"}, "Author 2:"),
        ({"title": " "}, "Title:"),
    ):
        refused = await client.post(base, data={**good, **bad})
        assert refused.status_code == 422 and label in refused.text, refused.text
        assert "title" in bad or "Kept title" in refused.text
    assert (await client.post(base, data={"title": "No token"})).status_code == 403
    assert (await client.post(base + "/resolve", data={"source": DOI})).status_code == 403


@pytest.mark.asyncio
async def test_browser_pages_need_the_owner(client: AsyncClient, auth_headers: dict):
    base, csrf = await _browser(client, auth_headers)
    client.cookies.set(settings.SESSION_COOKIE_NAME, create_browser_session_token("other@example.com"))
    for answer in (await client.get(base + "/new"), await client.post(base, data={"csrf": csrf, "title": "x"})):
        assert answer.status_code in (303, 404)
    client.cookies.clear()
    assert (await client.get(base + "/new")).headers["location"].startswith("/auth/login")
