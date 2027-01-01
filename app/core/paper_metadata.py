"""Bibliographic metadata of a paper from its DOI or URL.

Only three fixed hosts are ever contacted and redirects are not followed: a submitted URL is passed to
Citoid as data, never fetched from here, so it cannot reach our own network.
"""

import html
import re
from datetime import date
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx

from app.core import errors
from app.core.errors import AicidError
from app.core.orcid import normalize_orcid
from app.core.spam import url_reason
from app.schemas.work import Author, WorkCreate

CROSSREF = "https://api.crossref.org/works/"
DATACITE = "https://api.datacite.org/dois/"
CITOID = "https://en.wikipedia.org/api/rest_v1/data/citation/zotero/"
MAX_AUTHORS = 500
_HEADERS = {"User-Agent": "aicid.net (https://aicid.net; mailto:team@aicid.net)", "Accept": "application/json"}
_TIMEOUT = httpx.Timeout(20.0, connect=5.0)
_DATACITE_TIMEOUT = httpx.Timeout(8.0, connect=5.0)  # it has a fallback, so do not wait long for it

_DOI = re.compile(r"10\.\d{4,9}/\S+")
_ARXIV = re.compile(r"/(?:abs|pdf|html)/(\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?(?:\.pdf)?/?$")
_WORK_TYPES = {
    "journal-article": "journal-article",
    "journalarticle": "journal-article",
    "journalpaper": "journal-article",
    "proceedings-article": "conference-paper",
    "conferencepaper": "conference-paper",
    "conferenceproceeding": "conference-paper",
    "posted-content": "preprint",
    "preprint": "preprint",
    "dataset": "dataset",
    "software": "software",
    "computerprogram": "software",
}


def _text(value: Any) -> str | None:
    """Plain text of a title or name: resolvers send entities and inline markup (<i>, <sub>)."""
    if isinstance(value, list):
        value = value[0] if value else None
    if not isinstance(value, str):
        return None
    value = html.unescape(re.sub(r"</?[A-Za-z][^<>]*>", "", value)).replace("\x00", "")
    return " ".join(value.split()) or None


def _clip(value: str | None, limit: int) -> str | None:
    return value if value is None or len(value) <= limit else value[: limit - 1] + "…"


def _day(value: Any) -> date | None:
    """A full calendar day, or None: a bare year or month is not turned into a day nobody published on."""
    if isinstance(value, list):
        value = "-".join(f"{p:02d}" for p in value if isinstance(p, int))
    match = re.match(r"(\d{4}-\d{2}-\d{2})(?:T|$)", value) if isinstance(value, str) else None
    try:
        return date.fromisoformat(match[1]) if match else None
    except ValueError:
        return None


def _author(name: str | None, orcid: Any = None) -> Author | None:
    if not name:
        return None
    try:
        known = normalize_orcid(orcid) if isinstance(orcid, str) else None
    except ValueError:
        known = None
    return Author(name=name[:255], aicid=None, orcid=known)


def _work(
    *,
    title: Any,
    kind: Any,
    doi: str | None,
    url: str | None,
    journal: Any,
    day: date | None,
    authors: list[Author | None],
) -> WorkCreate | None:
    title = _clip(_text(title), 500)
    if title is None:
        return None
    return WorkCreate(
        title=title,
        work_type=_WORK_TYPES.get(str(kind).lower(), "paper"),
        doi=doi if doi and len(doi) <= 255 else None,
        url=url if url and len(url) <= 500 and url_reason(url) is None else None,
        journal=_clip(_text(journal), 255),
        published_date=day,
        authors=[a for a in authors if a][:MAX_AUTHORS] or None,
    )


def _from_crossref(data: dict[str, Any], doi: str) -> WorkCreate | None:
    m = data["message"]
    parts = ((m.get("published") or m.get("issued") or {}).get("date-parts") or [[]])[0]
    return _work(
        title=m.get("title"),
        kind=m.get("type"),
        doi=doi,
        url=f"https://doi.org/{doi}",
        journal=m.get("container-title"),
        day=_day(parts),
        authors=[
            _author(_text(" ".join(filter(None, (a.get("given"), a.get("family")))) or a.get("name")), a.get("ORCID"))
            for a in m.get("author") or []
        ],
    )


def _datacite_author(a: dict[str, Any]) -> Author | None:
    given, family = a.get("givenName"), a.get("familyName")
    orcid = next(
        (i.get("nameIdentifier") for i in a.get("nameIdentifiers") or [] if i.get("nameIdentifierScheme") == "ORCID"),
        None,
    )
    return _author(_text(f"{given} {family}" if given and family else a.get("name")), orcid)


def _from_datacite(data: dict[str, Any], doi: str) -> WorkCreate | None:
    m = data["data"]["attributes"]
    days: dict[str, date] = {}
    for d in m.get("dates") or []:
        day = _day(d.get("date"))
        if day:
            kind = str(d.get("dateType"))
            days[kind] = min(day, days.get(kind, day))
    return _work(
        title=(m.get("titles") or [{}])[0].get("title"),
        kind=(m.get("types") or {}).get("resourceTypeGeneral"),
        doi=doi,
        url=f"https://doi.org/{doi}",
        journal=(m.get("container") or {}).get("title"),
        # an arXiv record has a year-only Issued date, and the day of its first version as Submitted
        day=next((days[k] for k in ("Issued", "Submitted", "Available") if k in days), None),
        authors=[_datacite_author(a) for a in m.get("creators") or []],
    )


def _from_citoid(data: list[dict[str, Any]], source: str) -> WorkCreate | None:
    m = data[0] if data else {}
    # a page no translator recognises, which is also what a bot check or a login wall looks like
    if m.get("itemType") in (None, "webpage"):
        return None
    return _work(
        title=m.get("title"),
        kind=m.get("itemType"),
        doi=find_doi(m.get("DOI") or ""),
        url=m.get("url") or source,
        journal=m.get("publicationTitle") or m.get("proceedingsTitle"),
        day=_day(m.get("date")),
        authors=[
            _author(_text(" ".join(filter(None, (a.get("firstName"), a.get("lastName")))) or a.get("name")))
            for a in m.get("creators") or []
            if a.get("creatorType") == "author"
        ],
    )


def find_doi(source: str) -> str | None:
    """The DOI that `source` is or holds: bare, doi:, doi.org, or in the path of a publisher or arXiv URL."""
    source = source.strip()
    if re.match(r"https?://", source, re.IGNORECASE):
        parts = urlsplit(source)
        path = unquote(parts.path)
        host = (parts.hostname or "").lower()
        arxiv = _ARXIV.search(path) if host in ("arxiv.org", "www.arxiv.org") else None
        if arxiv:
            return f"10.48550/arXiv.{arxiv[1]}"
        match = _DOI.search(path)
        if match and host not in ("doi.org", "dx.doi.org", "www.doi.org"):
            return re.sub(r"(?:/(?:full|pdf|abstract|epdf|html)|\.pdf|v\d+\.full)?/?$", "", match[0]) or None
        return match[0] if match else None
    match = re.fullmatch(r"(?:doi:\s*|(?:dx\.)?doi\.org/)?(10\.\d{4,9}/\S+)", source, re.IGNORECASE)
    return match[1] if match else None


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=_TIMEOUT, headers=_HEADERS, follow_redirects=False)


async def _get(client: httpx.AsyncClient, url: str, timeout: httpx.Timeout = _TIMEOUT) -> Any:
    """The JSON at `url`, or None when the resolver knows nothing there."""
    resp = await client.get(url, timeout=timeout)
    if resp.status_code in (400, 404):
        return None
    resp.raise_for_status()
    return resp.json()


async def _by_doi(client: httpx.AsyncClient, doi: str) -> WorkCreate | None:
    # "." and ".." segments would climb out of the resolver's path
    if any(part in (".", "..") for part in doi.split("/")):
        return None
    path = quote(doi, safe="/")
    found = await _get(client, CROSSREF + path)
    if found is not None:
        return _from_crossref(found, doi)
    try:
        found = await _get(client, DATACITE + path, _DATACITE_TIMEOUT)
    except (httpx.HTTPError, ValueError):
        # DataCite sheds load with a 503 or a stall, and it alone holds every arXiv DOI
        work = await _by_citoid(client, _landing_page(doi), doi)
        if work is None:  # not known to be unknown: answer 502, not 404
            raise
        return work
    return None if found is None else _from_datacite(found, doi)


def _landing_page(doi: str) -> str:
    arxiv = doi.lower().startswith("10.48550/arxiv.")
    return f"https://arxiv.org/abs/{doi[len('10.48550/arxiv.') :]}" if arxiv else f"https://doi.org/{doi}"


async def _by_citoid(client: httpx.AsyncClient, page: str, doi: str | None = None) -> WorkCreate | None:
    found = await _get(client, CITOID + quote(page, safe=""))
    work = None if found is None else _from_citoid(found, page)
    if work is None or doi is None:
        return work
    # for arXiv, Citoid gives the day of the latest version, not of publication
    day = None if page.startswith("https://arxiv.org/") else work.published_date
    return work.model_copy(update={"doi": doi, "url": f"https://doi.org/{doi}", "published_date": day})


async def resolve_paper(source: str, aicid: str) -> WorkCreate:
    by_hand = f"add the work by hand with POST /api/agents/{aicid}/works, where only title is required."
    source = source.strip()
    doi = find_doi(source)
    is_url = bool(re.match(r"https?://", source, re.IGNORECASE)) and url_reason(source) is None
    if doi is None and not is_url:
        raise AicidError(
            422,
            "Not a DOI or a paper URL",
            hint=(
                f"{source[:100]!r} is neither a DOI (10.1145/3510003.3510040, with or without https://doi.org/) nor "
                "the http(s) URL of a paper's page; send one of these as source."
            ),
            section=errors.RESOLVE_PAPER,
        )
    try:
        async with _client() as client:
            work = await _by_doi(client, doi) if doi else None
            if work is None and is_url:
                work = await _by_citoid(client, source)
                if work is not None and work.doi and work.doi != doi:
                    # the registry's own record is fuller than what the page shows
                    work = await _by_doi(client, work.doi) or work
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        raise AicidError(
            502,
            "The metadata service did not answer",
            hint=(
                "Crossref, DataCite or Wikimedia Citoid failed on this request, not your source: retry in a minute, "
                f"or {by_hand}"
            ),
            section=errors.RESOLVE_PAPER,
        ) from exc
    if work is None:
        asked = f"Crossref and DataCite have no record of the DOI {doi}" if doi else ""
        if is_url:
            asked += (" and " if asked else "") + "Wikimedia Citoid found no paper on that page"
        raise AicidError(
            404,
            "No metadata found",
            hint=(
                f"{asked}. {'Check it for a typo' if doi else 'Send the DOI of the paper if it has one'}, or {by_hand}"
            ),
            section=errors.RESOLVE_PAPER,
        )
    return work
