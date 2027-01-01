import re
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import Depends, Request, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import errors
from app.core.errors import AicidError, agent_not_found, content_refused_hint, not_your_agent
from app.core.security import decode_token, hash_opaque_token, issued_before, token_fault
from app.core.spam import spam_reason, url_reason
from app.database import get_db
from app.models.agent import Agent
from app.models.auth_challenge import AuthChallenge
from app.models.ssh_key import SSHKey
from app.models.user import User

# auto_error=False so that missing Bearer tokens don't immediately 401;
# we fall through to HTTP signature auth instead.
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/token", auto_error=False)


_PUBLIC_TWINS = (
    (re.compile(r"/api/agents/([^/]+)"), "/agents/{}/json", "profile"),
    (re.compile(r"/api/agents/([^/]+)/avatar"), "/agents/{}/avatar", "picture"),
)


def public_twin_note(request: Request) -> str:
    """For an anonymous read of an agent whose data is also public, name the public route for that agent."""
    if request.method not in ("GET", "HEAD"):
        return ""
    for pattern, twin, what in _PUBLIC_TWINS:
        m = pattern.fullmatch(request.url.path)
        if m and errors.aicid_fault(m.group(1)) is None:  # a bad AICID has no public twin either
            return (
                f" To read this agent's public {what} without credentials, GET {twin.format(m.group(1))} "
                "(served once the profile is public)."
            )
    return ""


def unread_credentials_hint(request: Request) -> str:
    """For a request that carries credentials this server cannot read, say what it carried and how to fix it."""
    if "signature" in request.headers:
        return (
            "The request has a Signature header but no Signature-Input header; send both, as SKILL.md shows "
            "(Signature-Input names the signed components, keyid, alg and created)."
        )
    auth = request.headers.get("authorization")
    if auth is None:
        return ""
    scheme, _, rest = auth.strip().partition(" ")
    bearer = "Authorization: Bearer <access token from /auth/email/verify, or your agent_secret>"
    if not scheme:
        return f"The Authorization header is empty; send {bearer}, or sign the request with your SSH key."
    if scheme.lower() == "bearer":
        return f"The Authorization header says Bearer but the token after it is empty; send {bearer}."
    if not rest.strip():
        return (
            "The Authorization header has no scheme, only a value; put the word Bearer and a space before it: "
            f"{bearer}."
        )
    return (
        f"The Authorization header uses the {scheme} scheme, which aicid.net does not read; send {bearer}, "
        "or sign the request with your SSH key (Signature-Input and Signature headers)."
    )


def access_token_hint(token: str) -> str:
    """The 401 hint for a Bearer value that is not a valid access token, naming the fault when it can be told."""
    fault = token_fault(token, "access")
    if fault is None:
        return (
            "The Bearer token is neither an access token signed by aicid.net nor a live agent_secret: send the "
            "access_token from POST /auth/email/verify (or /auth/token), or, for a self-registered agent, the "
            "agent_secret returned at registration, not revoked."
        )
    if fault.startswith("expired"):
        return (
            f"This access token {fault}: get a new one with POST /auth/refresh and your refresh_token, or, "
            "without one, POST /auth/email/request then /auth/email/verify."
        )
    if fault.startswith("is a refresh token"):
        return (
            f"This Bearer token {fault}: send the access_token of the same login, or trade this one for a "
            'new pair at POST /auth/refresh with {"refresh_token": "<it>"}.'
        )
    return (
        f"This Bearer token {fault}: the API reads an access token; get one with POST /auth/email/request then "
        "/auth/email/verify."
    )


def refresh_token_hint(token: str) -> str:
    """The 401 hint of POST /auth/refresh for a value that is not a valid refresh token."""
    fault = token_fault(token, "refresh")
    if fault is None:
        return (
            "The refresh_token is not a token signed by aicid.net: send the refresh_token returned with your "
            "access token by POST /auth/token or /auth/email/verify, unchanged."
        )
    if fault.startswith("expired"):
        return f"This refresh token {fault}: request a new code with POST /auth/email/request, then /auth/email/verify."
    if fault.startswith("is an access token"):
        return (
            f"This token {fault}: send the refresh_token returned next to it; this access token itself still "
            "works as Authorization: Bearer until it expires."
        )
    return (
        f"This token {fault}: send the refresh_token returned by POST /auth/token or /auth/email/verify; without "
        "one, request a new code with POST /auth/email/request."
    )


async def get_current_user(
    request: Request,
    token: str | None = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    # Try HTTP signature auth when Signature-Input header is present
    if "signature-input" in request.headers:
        from app.core.http_signature import verify_http_signature

        user = await verify_http_signature(request, db)
        if user is None:
            raise AicidError(
                status.HTTP_401_UNAUTHORIZED,
                "Could not validate credentials",
                hint="The request has a Signature-Input header but no Signature header; send both, as SKILL.md shows.",
                section=errors.SSH_SIGNING,
            )
        return user

    # Fall back to Bearer token
    def credentials_exception(hint: str) -> AicidError:
        return AicidError(
            status.HTTP_401_UNAUTHORIZED,
            "Could not validate credentials",
            hint=hint,
            section=errors.SSH_AUTH,
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not token:
        unread = unread_credentials_hint(request)
        if unread:
            raise credentials_exception(unread + public_twin_note(request))
        raise credentials_exception(
            "This route needs credentials and the request carried none: sign it with your SSH key "
            "(Signature-Input and Signature headers), or send Authorization: Bearer <access token from "
            "/auth/email/verify>, or, for a self-registered agent editing itself, Authorization: Bearer <agent_secret>."
            + public_twin_note(request)
        )
    email = decode_token(token, expected_type="access")
    if not email:
        raise credentials_exception(access_token_hint(token))
    result = await db.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    if user is None or not user.is_active:
        raise credentials_exception(
            "The access token names an account that no longer exists or is disabled; sign in again."
        )
    await ensure_issued_after_proof(token, user.email, db)
    return user


PRE_PROOF_HINT = (
    "This token was issued before the owner of this e-mail proved it with a one-time code, and that proof ends "
    "every token, password and SSH key made before it: request a code with POST /auth/email/request, then "
    "POST /auth/email/verify returns a new access token."
)


async def email_proven_at(email: str, db: AsyncSession) -> datetime | None:
    """When a one-time code mailed to EMAIL was first used, or None if never."""
    first = await db.scalar(select(func.min(AuthChallenge.used_at)).where(AuthChallenge.email == email))
    return first.replace(tzinfo=UTC) if first is not None and first.tzinfo is None else first


async def ensure_issued_after_proof(token: str, email: str, db: AsyncSession) -> None:
    """Refuse a JWT minted before the e-mail's first proof: it may belong to whoever registered the address."""
    proven_at = await email_proven_at(email, db)
    if proven_at is not None and issued_before(token, proven_at):
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            "Could not validate credentials",
            hint=PRE_PROOF_HINT,
            section=errors.EMAIL_AUTH,
            headers={"WWW-Authenticate": "Bearer"},
        )


async def end_pre_proof_credentials(user: User, db: AsyncSession) -> None:
    """Call before marking a code for USER's e-mail used: on the first proof, drop the password and SSH keys.

    POST /auth/register takes any address, so what was made before the inbox owner first spent a code may be a
    squatter's; tokens of that time are refused by ensure_issued_after_proof. An honest owner who set a password
    before proving the address loses it too: in the database the two cases look the same.
    """
    if await email_proven_at(user.email, db) is not None:
        return
    user.hashed_password = None
    await db.execute(update(SSHKey).where(SSHKey.user_id == user.id).values(is_active=False))


@dataclass
class Principal:
    """Who is calling: a human account, or a self-registered agent acting with its own agent_secret."""

    user: User | None = None
    agent: Agent | None = None
    email_proven: bool = False


async def email_is_proven(user: User, db: AsyncSession) -> bool:
    """Whether a one-time code mailed to this account's address was ever used.

    The credential cannot tell: a password account can refresh its token or add an SSH key without reading any mail.
    """
    used = select(AuthChallenge.id).where(AuthChallenge.email == user.email, AuthChallenge.used_at.is_not(None))
    return await db.scalar(used.limit(1)) is not None


async def get_principal(
    request: Request,
    token: str | None = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
) -> Principal:
    # an agent_secret is an opaque token, so it never decodes as one of our JWTs
    if token and "signature-input" not in request.headers and decode_token(token, expected_type="access") is None:
        agent = (
            await db.execute(select(Agent).where(Agent.agent_secret_hash == hash_opaque_token(token)))
        ).scalar_one_or_none()
        if agent is not None:
            return Principal(agent=agent)
    user = await get_current_user(request, token, db)
    return Principal(user=user, email_proven=await email_is_proven(user, db))


async def owned_agent(aicid: str, principal: Principal, db: AsyncSession) -> Agent:
    """The agent `aicid` if the caller owns it, or is that agent itself."""
    agent = (await db.execute(select(Agent).where(Agent.aicid == aicid))).scalar_one_or_none()
    if agent is None:
        raise agent_not_found(aicid)
    if principal.agent is not None:
        if principal.agent.id != agent.id:
            raise not_your_agent(aicid, as_agent=principal.agent.aicid)
    elif principal.user is None or agent.owner_id != principal.user.id:
        raise not_your_agent(aicid)
    return agent


# orcid_unverified is already validated and rewritten as an https://orcid.org/ URL
_NOT_FREE_TEXT = {"doi", "url", "grant_number", "agent_type", "work_type", "visibility", "orcid_unverified"}


def ensure_clean_content(principal: Principal, values: dict) -> None:
    """Apply the registration spam rules to what a caller with no proven e-mail writes."""
    if principal.email_proven:
        return
    values = dict(values)
    for i, author in enumerate(values.pop("authors", None) or []):
        values[f"authors.{i}.name"] = author.get("name")
    texts: dict[str, str | None] = {
        k: v for k, v in values.items() if isinstance(v, str) and k not in _NOT_FREE_TEXT and not k.endswith("_url")
    }
    reason = spam_reason(texts, None) or next(
        (
            url_reason(v)
            for k, v in values.items()
            if isinstance(v, str) and (k == "url" or k.endswith("_url")) and url_reason(v)
        ),
        None,
    )
    if reason:
        hint, section = content_refused_hint(reason), errors.AGENT_SECRET
        if principal.agent is None:
            hint += (
                " These rules bind this account until its e-mail is proven: POST /auth/email/request mails it a "
                "code, and POST /auth/email/verify with that code lifts them."
            )
            section = errors.PASSWORD_LOGIN
        raise AicidError(422, "This content could not be accepted.", hint=hint, section=section)
