"""
OAuth2 Authorization Code flow.

Endpoints:
  POST /oauth/clients           — register a new client (requires user auth)
  GET  /oauth/clients           — list my clients
  GET  /oauth/authorize         — show authorization page (GET) or redirect with code (POST)
  POST /oauth/token             — exchange code for access token
"""

import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import errors
from app.core.deps import get_current_user
from app.core.errors import AicidError
from app.core.security import hash_password, verify_password
from app.database import get_db
from app.models.oauth import OAuthAuthCode, OAuthClient, OAuthToken
from app.models.user import User
from app.schemas.oauth import OAuthClientCreate, OAuthClientCreated, OAuthClientRead, OAuthTokenResponse
from app.templating import templates

router = APIRouter()

VALID_SCOPES = {"read:agent", "write:agent", "read:works", "write:works"}
TOKEN_LIFETIME_SECONDS = 3600


def _validate_scopes(requested: str) -> str:
    parts = set(requested.split())
    invalid = parts - VALID_SCOPES
    if invalid:
        raise AicidError(
            400,
            f"Invalid scopes: {invalid}",
            hint=f"Drop {', '.join(sorted(invalid))} from scope; the scopes are {', '.join(sorted(VALID_SCOPES))}, space-separated.",
            section=errors.TOP,
        )
    return " ".join(parts)


@router.post("/clients", response_model=OAuthClientCreated, status_code=status.HTTP_201_CREATED)
async def register_client(
    body: OAuthClientCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _validate_scopes(body.scopes)
    raw_secret = secrets.token_urlsafe(32)
    client_id = secrets.token_urlsafe(16)
    client = OAuthClient(
        owner_id=current_user.id,
        client_id=client_id,
        client_secret_hash=hash_password(raw_secret),
        name=body.name,
        redirect_uris=body.redirect_uris,
        scopes=body.scopes,
    )
    db.add(client)
    await db.commit()
    await db.refresh(client)
    return OAuthClientCreated(
        id=client.id,
        client_id=client.client_id,
        name=client.name,
        redirect_uris=client.redirect_uris,
        scopes=client.scopes,
        created_at=client.created_at,
        client_secret=raw_secret,
    )


@router.get("/clients", response_model=list[OAuthClientRead])
async def list_clients(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(OAuthClient).where(OAuthClient.owner_id == current_user.id))
    return result.scalars().all()


@router.get("/authorize", response_class=HTMLResponse)
async def authorize_page(
    request: Request,
    response_type: str = Query(...),
    client_id: str = Query(...),
    redirect_uri: str = Query(...),
    scope: str = Query("read:agent"),
    state: str = Query(""),
    db: AsyncSession = Depends(get_db),
):
    """Show the authorization consent page."""
    if response_type != "code":
        raise AicidError(
            400,
            "Only response_type=code is supported",
            hint=f"Set response_type=code (got {response_type!r}); the authorization-code flow is the only one.",
            section=errors.TOP,
        )

    result = await db.execute(select(OAuthClient).where(OAuthClient.client_id == client_id))
    client = result.scalar_one_or_none()
    if client is None:
        raise AicidError(
            400,
            "Unknown client_id",
            hint=f"No OAuth client has client_id {client_id!r}; use the client_id returned by POST /oauth/clients, or GET /oauth/clients to list yours.",
            section=errors.TOP,
        )
    if redirect_uri not in client.redirect_uris.splitlines():
        raise AicidError(
            400,
            "redirect_uri not allowed",
            hint=f"{redirect_uri!r} is not among the redirect URIs registered for this client; send one of them exactly, character for character.",
            section=errors.TOP,
        )

    return templates.TemplateResponse(
        request,
        "oauth_authorize.html",
        {
            "client": client,
            "redirect_uri": redirect_uri,
            "scope": scope,
            "state": state,
        },
    )


@router.post("/authorize", response_class=RedirectResponse, status_code=302)
async def authorize_submit(
    response_type: str = Form(...),
    client_id: str = Form(...),
    redirect_uri: str = Form(...),
    scope: str = Form("read:agent"),
    state: str = Form(""),
    email: str = Form(...),
    password: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    """User submits credentials to approve the OAuth request."""
    result = await db.execute(select(OAuthClient).where(OAuthClient.client_id == client_id))
    client = result.scalar_one_or_none()
    if client is None or redirect_uri not in client.redirect_uris.splitlines():
        raise AicidError(
            400,
            "Invalid client or redirect_uri",
            hint="Resubmit the consent form from the page GET /oauth/authorize rendered; client_id and redirect_uri must be those of a registered client.",
            section=errors.TOP,
        )

    result = await db.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    if user is not None and not user.hashed_password:
        raise AicidError(
            401,
            "Invalid credentials",
            hint=(
                "This account has no password (it was made by e-mail code), so this form cannot approve with it; "
                "sign in by e-mail code with POST /auth/email/request, or approve with an account that has a password."
            ),
            section=errors.EMAIL_AUTH,
        )
    if not user or not user.hashed_password or not verify_password(password, user.hashed_password):
        raise AicidError(
            401,
            "Invalid credentials",
            hint="This e-mail and password do not match an account with a password; check them, or set a password on the account first.",
            section=errors.TOP,
        )

    code = secrets.token_urlsafe(32)
    auth_code = OAuthAuthCode(
        client_id=client.id,
        user_id=user.id,
        code=code,
        scopes=scope,
        redirect_uri=redirect_uri,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    db.add(auth_code)
    await db.commit()

    params = {"code": code}
    if state:
        params["state"] = state
    return RedirectResponse(f"{redirect_uri}?{urlencode(params)}", status_code=302)


@router.post("/token", response_model=OAuthTokenResponse)
async def token_exchange(
    grant_type: str = Form(...),
    code: str = Form(None),
    redirect_uri: str = Form(None),
    client_id: str = Form(...),
    client_secret: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    if grant_type != "authorization_code":
        raise AicidError(
            400,
            "Only authorization_code grant is supported",
            hint=f"Set grant_type=authorization_code (got {grant_type!r}).",
            section=errors.TOP,
        )

    result = await db.execute(select(OAuthClient).where(OAuthClient.client_id == client_id))
    client = result.scalar_one_or_none()
    if client is None or not verify_password(client_secret, client.client_secret_hash):
        raise AicidError(
            401,
            "Invalid client credentials",
            hint="client_id and client_secret must be the pair POST /oauth/clients returned; the secret is shown only once, so create a new client if it is lost.",
            section=errors.TOP,
        )

    result = await db.execute(select(OAuthAuthCode).where(OAuthAuthCode.code == code))
    auth_code = result.scalar_one_or_none()
    if (
        auth_code is None
        or auth_code.used
        or auth_code.client_id != client.id
        or auth_code.redirect_uri != redirect_uri
        or auth_code.expires_at < datetime.now(timezone.utc)
    ):
        raise AicidError(
            400,
            "Invalid or expired authorization code",
            hint="An authorization code works once, within 10 minutes, for the client and redirect_uri it was issued to; send the same redirect_uri as in /oauth/authorize, or restart the authorization.",
            section=errors.TOP,
        )

    auth_code.used = True
    access_token = secrets.token_urlsafe(48)
    token = OAuthToken(
        client_id=client.id,
        user_id=auth_code.user_id,
        access_token=access_token,
        scopes=auth_code.scopes,
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=TOKEN_LIFETIME_SECONDS),
    )
    db.add(token)
    await db.commit()

    return OAuthTokenResponse(
        access_token=access_token,
        expires_in=TOKEN_LIFETIME_SECONDS,
        scope=auth_code.scopes,
    )
