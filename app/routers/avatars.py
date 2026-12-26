"""Agent avatars: raw API and browser uploads, with visibility-checked reads."""

import secrets
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.routing import APIRoute
from limits import RateLimitItemPerMinute
from limits.storage import MemoryStorage
from limits.strategies import FixedWindowRateLimiter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from app.core import errors
from app.core.avatars import (
    FORM_OVERHEAD,
    FORMATS,
    MAX_BYTES,
    image_error,
    invalid_crop,
    remove_avatar,
    save_avatar,
    upload_too_large,
)
from app.core.deps import Principal, get_principal, owned_agent
from app.core.errors import AicidError, agent_not_found
from app.database import get_db
from app.models.agent import Agent, AgentAvatar
from app.routers.manage import _get_browser_user, _login_redirect, avatar_csrf, dashboard
from app.routers.public import _publicly_visible


class AvatarRoute(APIRoute):
    """Bound even chunked bodies, before signature verification or multipart parsing."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def limited(request: Request):
            remaining = MAX_BYTES + (FORM_OVERHEAD if request.method == "POST" else 0)

            async def receive():
                nonlocal remaining
                message = await request.receive()
                remaining -= len(message.get("body", b""))
                if remaining < 0:
                    raise upload_too_large()
                return message

            return await handle(Request(request.scope, receive))

        return limited


router = APIRouter(route_class=AvatarRoute)
CLAIM_HINT = "The operator must confirm the claim before uploading an avatar."
_limiter = FixedWindowRateLimiter(MemoryStorage())
_per_owner = RateLimitItemPerMinute(10)
_per_ip = RateLimitItemPerMinute(60)
_webp: dict[int | str, dict[str, Any]] = {
    200: {"content": {"image/webp": {"schema": {"type": "string", "format": "binary"}}}}
}
_upload = {
    "requestBody": {
        "required": True,
        "content": {mime: {"schema": {"type": "string", "format": "binary"}} for mime in FORMATS},
    }
}


def check_upload(request: Request, agent: Agent) -> None:
    if not agent.can_upload_avatar:
        raise AicidError(
            403,
            "Claim required",
            hint=CLAIM_HINT,
            section=errors.CLAIM,
        )
    ip = request.client.host if request.client else "unknown"
    if not _limiter.hit(_per_owner, "owner", str(agent.owner_id)) or not _limiter.hit(_per_ip, "ip", ip):
        raise AicidError(
            429,
            "Too many avatar uploads",
            hint="Wait a minute before trying again.",
            section=errors.AVATARS,
            headers={"Retry-After": "60"},
        )


async def avatar_response(
    db: AsyncSession, agent_id: int, *, missing_hint: str, public_request: Request | None = None
) -> Response:
    result = await db.execute(select(AgentAvatar.data, AgentAvatar.etag).where(AgentAvatar.agent_id == agent_id))
    row = result.one_or_none()
    if row is None:
        raise AicidError(
            404,
            "No avatar",
            hint=missing_hint,
            section=errors.AVATARS,
            headers={"Cache-Control": "no-store"},
        )
    data, etag = row
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    if public_request is not None:
        headers.update({"Cache-Control": "no-cache, must-revalidate", "ETag": f'"{etag}"'})
        tags = public_request.headers.get("if-none-match", "").split(",")
        if any(tag.strip().removeprefix("W/") in ("*", headers["ETag"]) for tag in tags):
            return Response(status_code=304, headers=headers)
    return Response(data, media_type="image/webp", headers=headers)


@router.get("/agents/{aicid}/avatar", response_class=Response, responses=_webp)
async def public_avatar(request: Request, aicid: str, db: AsyncSession = Depends(get_db)):
    """Read the avatar of a publicly visible profile, including a limited profile by direct link."""
    agent = await db.scalar(select(Agent).where(Agent.aicid == aicid))
    if agent is None or not _publicly_visible(agent):
        raise agent_not_found(aicid, public=True)
    return await avatar_response(
        db, agent.id, missing_hint="Use the default robot for this agent.", public_request=request
    )


async def api_agent(
    request: Request,
    aicid: str,
    principal: Principal = Depends(get_principal),
    db: AsyncSession = Depends(get_db),
) -> Agent:
    if "signature-input" in request.headers:
        required = {"@method", "@path", "@authority", "date"}
        if request.method == "PUT":
            required.add("content-digest")
        if not required.issubset(request.state.signed_components):
            raise AicidError(
                401,
                "Incomplete avatar signature",
                hint="Sign these components: " + ", ".join(sorted(required)),
                section=errors.SSH_SIGNING,
            )
    return await owned_agent(aicid, principal, db)


@router.get("/api/agents/{aicid}/avatar", response_class=Response, responses=_webp)
async def read_avatar(agent: Agent = Depends(api_agent), db: AsyncSession = Depends(get_db)):
    """Read your agent's stored thumbnail, including on a private profile."""
    hint = "PUT an image to this URL to add one." if agent.can_upload_avatar else CLAIM_HINT
    return await avatar_response(db, agent.id, missing_hint=hint)


@router.put("/api/agents/{aicid}/avatar", status_code=204, openapi_extra=_upload)
async def upload_avatar(request: Request, agent: Agent = Depends(api_agent), db: AsyncSession = Depends(get_db)):
    """Replace the avatar with a centered 256px thumbnail of a still image (5 MiB maximum)."""
    check_upload(request, agent)
    await save_avatar(db, agent.id, await request.body(), request.headers.get("content-type", ""))


@router.delete("/api/agents/{aicid}/avatar", status_code=204)
async def delete_avatar(agent: Agent = Depends(api_agent), db: AsyncSession = Depends(get_db)):
    """Restore the robot. Safe to repeat."""
    await remove_avatar(db, agent.id)


def session_expired() -> AicidError:
    return AicidError(
        401, "Session expired. Sign in again.", hint="Open /manage to sign in.", headers={"Cache-Control": "no-store"}
    )


@router.get("/manage/agents/{aicid}/avatar", include_in_schema=False)
async def preview(request: Request, aicid: str, db: AsyncSession = Depends(get_db)):
    user = await _get_browser_user(request, db)
    if user is None:
        raise session_expired()
    agent = await db.scalar(select(Agent).where(Agent.aicid == aicid, Agent.owner_id == user.id))
    if agent is None:
        raise agent_not_found(aicid)
    hint = "Choose a picture for this agent in /manage." if agent.can_upload_avatar else CLAIM_HINT
    return await avatar_response(db, agent.id, missing_hint=hint)


@router.post("/manage/agents/{aicid}/avatar", include_in_schema=False)
async def upload_from_browser(request: Request, aicid: str, db: AsyncSession = Depends(get_db)):
    return await browser_avatar(request, aicid, db, remove=False)


@router.post("/manage/agents/{aicid}/avatar/delete", include_in_schema=False)
async def remove_from_browser(request: Request, aicid: str, db: AsyncSession = Depends(get_db)):
    return await browser_avatar(request, aicid, db, remove=True)


async def browser_avatar(request: Request, aicid: str, db: AsyncSession, *, remove: bool):
    user = await _get_browser_user(request, db)
    ajax = request.headers.get("accept") == "application/json"
    if user is None:
        if ajax:
            raise session_expired()
        return _login_redirect("/manage")
    agent = await db.scalar(select(Agent).where(Agent.aicid == aicid, Agent.owner_id == user.id))
    if agent is None:
        raise agent_not_found(aicid)

    try:
        # Bound the entire form before the multipart parser opens any temporary files.
        await request.body()
        async with request.form(max_files=1, max_fields=2) as form:
            token = form.get("csrf")
            if not isinstance(token, str) or not secrets.compare_digest(
                token.encode(), avatar_csrf(request, aicid).encode()
            ):
                raise AicidError(
                    403, "Refresh this page before changing the avatar.", hint="Use the current form on /manage."
                )
            if remove:
                await remove_avatar(db, agent.id)
            else:
                check_upload(request, agent)
                file = form.get("avatar")
                if not isinstance(file, UploadFile) or not file.filename:
                    raise image_error(422, "Choose an image first.", hint="Select an image file in the avatar field.")
                crop = form.get("crop")
                if crop is not None and not isinstance(crop, str):
                    raise invalid_crop()
                await save_avatar(db, agent.id, await file.read(), file.content_type or "", crop=crop)
    except AicidError as exc:
        if ajax:
            raise
        return await dashboard(request, db, user, avatar_errors={aicid: exc.detail}, status_code=exc.status_code)
    if ajax:
        return Response(status_code=204)
    return RedirectResponse(f"/manage?avatar_saved={aicid}#{aicid}", status_code=303)
