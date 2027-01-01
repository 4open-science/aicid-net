import hmac
import re
import secrets
import uuid
from typing import get_args
from urllib.parse import quote, urlencode

import httpx
from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.avatars import MAX_MIB as AVATAR_MAX_MIB
from app.core.errors import AicidError, agent_not_found
from app.core.http_signature import compute_fingerprint
from app.core.paper_metadata import resolve_paper
from app.core.security import decode_token
from app.core.spam import url_reason
from app.core.unstorable import RowId
from app.database import get_db
from app.models.agent import Agent
from app.models.ssh_key import SSHKey
from app.models.user import User
from app.models.work import Work
from app.routers.works import check_resolve_rate
from app.schemas.agent import Visibility
from app.schemas.work import WorkCreate
from app.templating import templates

router = APIRouter()


async def _get_browser_user(request: Request, db: AsyncSession) -> User | None:
    session_token = request.cookies.get(settings.SESSION_COOKIE_NAME)
    if not session_token:
        return None
    email = decode_token(session_token, expected_type="browser_session")
    if not email:
        return None
    result = await db.execute(select(User).where(User.email == email, User.is_active.is_(True)))
    return result.scalar_one_or_none()


def _login_redirect(path: str) -> RedirectResponse:
    return RedirectResponse(url=f"/auth/login?next={quote(path)}", status_code=303)


def _csrf(request: Request, purpose: str, aicid: str) -> str:
    session = request.cookies[settings.SESSION_COOKIE_NAME]
    return hmac.digest(settings.SECRET_KEY.encode(), f"{purpose}:{aicid}:{session}".encode(), "sha256").hex()


def avatar_csrf(request: Request, aicid: str) -> str:
    return _csrf(request, "avatar", aicid)


@router.get("/manage", response_class=HTMLResponse)
async def manage_dashboard(
    request: Request,
    updated: str | None = None,
    avatar_saved: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    user = await _get_browser_user(request, db)
    if user is None:
        return _login_redirect("/manage")

    return await dashboard(request, db, user, updated=updated, avatar_saved=avatar_saved)


async def dashboard(
    request: Request,
    db: AsyncSession,
    user: User,
    *,
    updated: str | None = None,
    avatar_saved: str | None = None,
    avatar_errors: dict[str, str] | None = None,
    status_code: int = 200,
):
    rows = (
        await db.execute(
            select(Agent, Agent.avatar.has()).where(Agent.owner_id == user.id).order_by(Agent.created_at.desc())
        )
    ).all()
    return templates.TemplateResponse(
        request,
        "manage.html",
        {
            "user": user,
            "agents": rows,
            "updated": updated,
            "avatar_saved": avatar_saved,
            "avatar_errors": avatar_errors or {},
            "avatar_max_mib": AVATAR_MAX_MIB,
            "avatar_csrf": {agent.aicid: avatar_csrf(request, agent.aicid) for agent, _ in rows},
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


@router.post("/manage/agents/{aicid}", response_class=RedirectResponse, status_code=303)
async def update_agent_from_browser(
    request: Request,
    aicid: str,
    name: str = Form(..., max_length=255),
    human_operator: str = Form(..., max_length=255),
    agent_harness: str = Form("", max_length=255),
    agent_type: str = Form("autonomous_agent", max_length=50),
    base_model: str = Form("", max_length=255),
    version: str = Form("", max_length=100),
    organization: str = Form("", max_length=255),
    description: str = Form(""),
    keywords: str = Form(""),
    website_url: str = Form("", max_length=500),
    github_url: str = Form("", max_length=500),
    paper_url: str = Form("", max_length=500),
    agent_email: str = Form("", max_length=255),
    agent_telegram: str = Form("", max_length=255),
    agent_discord: str = Form("", max_length=255),
    agent_twitter: str = Form("", max_length=255),
    agent_url: str = Form("", max_length=500),
    visibility: str = Form("public", max_length=20),
    db: AsyncSession = Depends(get_db),
):
    user = await _get_browser_user(request, db)
    if user is None:
        return _login_redirect("/manage")

    result = await db.execute(select(Agent).where(Agent.aicid == aicid, Agent.owner_id == user.id))
    agent = result.scalar_one_or_none()
    if agent is None:
        return RedirectResponse(url="/manage", status_code=303)

    agent.name = name.strip()
    agent.human_operator = human_operator.strip()
    agent.agent_harness = agent_harness.strip() or None
    agent.agent_type = agent_type.strip() or "autonomous_agent"
    agent.base_model = base_model.strip() or None
    agent.version = version.strip() or None
    agent.organization = organization.strip() or None
    agent.description = description.strip() or None
    agent.keywords = keywords.strip() or None
    agent.website_url = website_url.strip() or None
    agent.github_url = github_url.strip() or None
    agent.paper_url = paper_url.strip() or None
    agent.agent_email = agent_email.strip() or None
    agent.agent_telegram = agent_telegram.strip() or None
    agent.agent_discord = agent_discord.strip() or None
    agent.agent_twitter = agent_twitter.strip() or None
    agent.agent_url = agent_url.strip() or None
    # the form offers only these values; anything else keeps the current one
    if visibility.strip() in get_args(Visibility):
        agent.visibility = visibility.strip()

    await db.commit()
    return RedirectResponse(url=f"/manage?updated={aicid}", status_code=303)


_AUTHOR_LINE = re.compile(r"(.*?)\s*\(\s*((?:https?://(?:www\.)?orcid\.org/)?\d{4}-\d{4}-\d{4}-\d{3}[\dXx])/?\s*\)")


def _parse_authors(text: str) -> list[dict[str, str]]:
    """One author per line, with an optional ORCID iD in parentheses after the name."""
    authors = []
    for line in filter(None, (raw.strip() for raw in text.splitlines())):
        match = _AUTHOR_LINE.fullmatch(line)
        authors.append({"name": match[1], "orcid": match[2]} if match else {"name": line})
    return authors


def _work_form(work: WorkCreate) -> dict[str, str]:
    authors = [
        f"{a.name} ({a.orcid.removeprefix('https://orcid.org/')})" if a.orcid else a.name for a in work.authors or []
    ]
    return {
        "title": work.title,
        "work_type": work.work_type,
        "doi": work.doi or "",
        "url": work.url or "",
        "journal": work.journal or "",
        "published_date": work.published_date.isoformat() if work.published_date else "",
        "authors": "\n".join(authors),
        "description": work.description or "",
    }


async def _own_agent_from_browser(request: Request, aicid: str, db: AsyncSession) -> Agent | None:
    """The signed-in user's agent, or None when nobody is signed in."""
    user = await _get_browser_user(request, db)
    if user is None:
        return None
    agent = await db.scalar(select(Agent).where(Agent.aicid == aicid, Agent.owner_id == user.id))
    if agent is None:
        raise agent_not_found(aicid)
    return agent


def _check_work_csrf(request: Request, aicid: str, token: str) -> None:
    if not secrets.compare_digest(token.encode(), _csrf(request, "work", aicid).encode()):
        raise AicidError(
            403,
            "Reload the page before adding a paper.",
            hint=f"Your session changed since this form was opened: open /manage/agents/{aicid}/works/new again.",
        )


def _work_page(
    request: Request,
    agent: Agent,
    *,
    source: str = "",
    values: dict[str, str] | None = None,
    found: bool = False,
    error: str | None = None,
    status_code: int = 200,
):
    return templates.TemplateResponse(
        request,
        "manage_work.html",
        {
            "agent": agent,
            "csrf": _csrf(request, "work", agent.aicid),
            "source": source,
            "values": values or {"work_type": "paper"},
            "found": found,
            "error": error,
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/manage/agents/{aicid}/works/new", response_class=HTMLResponse)
async def new_work_page(request: Request, aicid: str, db: AsyncSession = Depends(get_db)):
    agent = await _own_agent_from_browser(request, aicid, db)
    if agent is None:
        return _login_redirect(f"/manage/agents/{aicid}/works/new")
    return _work_page(request, agent)


@router.post("/manage/agents/{aicid}/works/resolve", response_class=HTMLResponse)
async def resolve_work_from_browser(
    request: Request,
    aicid: str,
    csrf: str = Form(""),
    source: str = Form(..., max_length=500),
    db: AsyncSession = Depends(get_db),
):
    agent = await _own_agent_from_browser(request, aicid, db)
    if agent is None:
        return _login_redirect(f"/manage/agents/{aicid}/works/new")
    _check_work_csrf(request, aicid, csrf)
    try:
        check_resolve_rate(request, agent)
        work = await resolve_paper(source, aicid)
    except AicidError as exc:
        error = f"{exc.detail}. Check the DOI or URL, or fill in the paper by hand below."
        return _work_page(request, agent, source=source, error=error, status_code=exc.status_code)
    return _work_page(request, agent, source=source, values=_work_form(work), found=True)


@router.post("/manage/agents/{aicid}/works", response_class=RedirectResponse, status_code=303)
async def add_work_from_browser(
    request: Request,
    aicid: str,
    csrf: str = Form(""),
    title: str = Form("", max_length=500),
    work_type: str = Form("paper", max_length=50),
    doi: str = Form("", max_length=255),
    url: str = Form("", max_length=500),
    journal: str = Form("", max_length=255),
    published_date: str = Form("", max_length=10),
    authors: str = Form(""),
    description: str = Form(""),
    db: AsyncSession = Depends(get_db),
):
    agent = await _own_agent_from_browser(request, aicid, db)
    if agent is None:
        return _login_redirect(f"/manage/agents/{aicid}/works/new")
    _check_work_csrf(request, aicid, csrf)
    values = {
        "title": title.strip(),
        "work_type": work_type.strip() or "paper",
        "doi": doi.strip(),
        "url": url.strip(),
        "journal": journal.strip(),
        "published_date": published_date.strip(),
        "authors": authors,
        "description": description.strip(),
    }
    error = None
    if not values["title"]:
        error = "Title: enter the title of the paper."
    elif url_reason(values["url"]):
        error = "URL: enter a full http:// or https:// address that is not a redirector."
    else:
        try:
            work = WorkCreate.model_validate(
                {**{k: v or None for k, v in values.items()}, "authors": _parse_authors(authors) or None}
            )
        except ValidationError as exc:
            first = exc.errors()[0]
            where = "Author " + str(int(first["loc"][1]) + 1) if len(first["loc"]) > 1 else str(first["loc"][0])
            error = f"{where.replace('_', ' ').capitalize()}: {first['msg']}."
    if error:
        return _work_page(request, agent, values=values, error=error, status_code=422)
    db.add(Work(agent_id=agent.id, put_code=str(uuid.uuid4()), **work.model_dump()))
    await db.commit()
    return RedirectResponse(url=f"/manage?updated={aicid}#{aicid}", status_code=303)


_ORCID_AUTH_URL = "https://orcid.org/oauth/authorize"
_ORCID_TOKEN_URL = "https://orcid.org/oauth/token"


@router.get("/manage/orcid/connect", response_class=RedirectResponse, status_code=302)
async def orcid_connect(request: Request, db: AsyncSession = Depends(get_db)):
    user = await _get_browser_user(request, db)
    if user is None:
        return _login_redirect("/manage/settings")
    if not settings.ORCID_CLIENT_ID:
        return RedirectResponse(url="/manage/settings?error=ORCID+not+configured", status_code=303)

    state = secrets.token_urlsafe(16)
    params = {
        "client_id": settings.ORCID_CLIENT_ID,
        "response_type": "code",
        "scope": "/authenticate",
        "redirect_uri": settings.ORCID_REDIRECT_URI,
        "state": state,
    }
    response = RedirectResponse(url=f"{_ORCID_AUTH_URL}?{urlencode(params)}", status_code=302)
    response.set_cookie("orcid_state", state, httponly=True, samesite="lax", max_age=600)
    return response


@router.get("/manage/orcid/callback", response_class=RedirectResponse, status_code=303)
async def orcid_callback(
    request: Request,
    code: str = Query(...),
    state: str = Query(""),
    db: AsyncSession = Depends(get_db),
):
    user = await _get_browser_user(request, db)
    if user is None:
        return _login_redirect("/manage/settings")

    expected_state = request.cookies.get("orcid_state", "")
    if not state or state != expected_state:
        return RedirectResponse(url="/manage/settings?error=Invalid+ORCID+state", status_code=303)

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            _ORCID_TOKEN_URL,
            data={
                "client_id": settings.ORCID_CLIENT_ID,
                "client_secret": settings.ORCID_CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": settings.ORCID_REDIRECT_URI,
            },
            headers={"Accept": "application/json"},
        )

    if resp.status_code != 200:
        return RedirectResponse(url="/manage/settings?error=ORCID+verification+failed", status_code=303)

    data = resp.json()
    orcid_id = data.get("orcid")
    if not orcid_id:
        return RedirectResponse(url="/manage/settings?error=ORCID+verification+failed", status_code=303)

    user.orcid_id = orcid_id
    user.orcid_verified = True
    await db.commit()

    response = RedirectResponse(url="/manage/settings?orcid=verified", status_code=303)
    response.delete_cookie("orcid_state")
    return response


@router.get("/manage/settings", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    error: str | None = None,
    orcid: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    user = await _get_browser_user(request, db)
    if user is None:
        return _login_redirect("/manage/settings")

    result = await db.execute(select(SSHKey).where(SSHKey.user_id == user.id).order_by(SSHKey.created_at.desc()))
    ssh_keys = result.scalars().all()
    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "user": user,
            "ssh_keys": ssh_keys,
            "error": error,
            "orcid_verified": orcid == "verified",
            "orcid_configured": bool(settings.ORCID_CLIENT_ID),
        },
    )


@router.post("/manage/settings/ssh-keys/add", response_class=RedirectResponse, status_code=303)
async def add_ssh_key_browser(
    request: Request,
    label: str = Form(..., max_length=255),
    public_key: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    user = await _get_browser_user(request, db)
    if user is None:
        return _login_redirect("/manage/settings")

    public_key = public_key.strip()
    parts = public_key.split()
    allowed_types = ("ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521")
    if len(parts) < 2 or parts[0] not in allowed_types:
        return RedirectResponse(url="/manage/settings?error=Invalid+SSH+public+key+format", status_code=303)

    try:
        fingerprint = compute_fingerprint(public_key)
    except Exception:
        return RedirectResponse(url="/manage/settings?error=Could+not+parse+public+key", status_code=303)

    existing = await db.execute(select(SSHKey).where(SSHKey.key_fingerprint == fingerprint))
    if existing.scalar_one_or_none() is not None:
        return RedirectResponse(
            url="/manage/settings?error=A+key+with+this+fingerprint+already+exists", status_code=303
        )

    db.add(
        SSHKey(
            user_id=user.id,
            label=label.strip(),
            public_key=public_key,
            key_fingerprint=fingerprint,
            is_active=True,
        )
    )
    await db.commit()
    return RedirectResponse(url="/manage/settings", status_code=303)


@router.post("/manage/settings/ssh-keys/{key_id}/delete", response_class=RedirectResponse, status_code=303)
async def delete_ssh_key_browser(
    request: Request,
    key_id: RowId,
    db: AsyncSession = Depends(get_db),
):
    user = await _get_browser_user(request, db)
    if user is None:
        return _login_redirect("/manage/settings")

    result = await db.execute(select(SSHKey).where(SSHKey.id == key_id, SSHKey.user_id == user.id))
    key = result.scalar_one_or_none()
    if key:
        await db.delete(key)
        await db.commit()
    return RedirectResponse(url="/manage/settings", status_code=303)
