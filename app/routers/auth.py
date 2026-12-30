from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Form, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import errors
from app.core.deps import end_pre_proof_credentials, ensure_issued_after_proof, get_current_user
from app.core.email import EmailDeliveryError, send_email
from app.core.errors import AicidError
from app.core.security import (
    create_access_token,
    create_browser_session_token,
    create_refresh_token,
    decode_token,
    generate_opaque_token,
    hash_opaque_token,
    hash_password,
    verify_password,
)
from app.database import get_db
from app.models.agent import MODERATION_PENDING_EMAIL, Agent
from app.models.auth_challenge import AuthChallenge
from app.models.user import User
from app.schemas.user import (
    EmailLoginRequest,
    EmailLoginRequestResponse,
    EmailLoginVerify,
    PasswordlessToken,
    Token,
    TokenRefresh,
    UserCreate,
    UserRead,
)
from app.templating import templates

router = APIRouter()

AUTH_CHALLENGE_PURPOSE_API = "api_login"
AUTH_CHALLENGE_PURPOSE_BROWSER = "browser_login"
EMAIL_DELIVERY_FAILED_DETAIL = (
    "We could not confirm that the login email was sent. If it does not arrive within a few minutes, "
    "please try again or contact team@aicid.net."
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _safe_next_path(next_path: str | None) -> str:
    if not next_path or not next_path.startswith("/") or next_path.startswith("//"):
        return "/manage"
    return next_path


async def _get_active_user(email: str, db: AsyncSession) -> User | None:
    result = await db.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    if user is None or not user.is_active:
        return None
    return user


async def _create_auth_challenge(
    *,
    email: str,
    purpose: str,
    db: AsyncSession,
    expire_minutes: int | None = None,
) -> str:
    token = generate_opaque_token()
    challenge = AuthChallenge(
        email=email,
        purpose=purpose,
        token_hash=hash_opaque_token(token),
        expires_at=_utcnow() + timedelta(minutes=expire_minutes or settings.AUTH_CHALLENGE_EXPIRE_MINUTES),
    )
    db.add(challenge)
    await db.commit()
    return token


class AuthChallengeError(AicidError):
    def __init__(self, *, used_at: datetime | None = None) -> None:
        if used_at is not None:
            hint = f"This code was already used at {used_at.isoformat()} and works only once; request a new one."
        else:
            hint = (
                "This code is unknown or older than its lifetime; copy it exactly from the latest e-mail, "
                "or request a new one."
            )
        super().__init__(401, "Invalid or expired login challenge", hint=hint, section=errors.EMAIL_AUTH)
        self.used_at = used_at


async def _consume_auth_challenge(*, token: str, purpose: str, db: AsyncSession) -> User:
    result = await db.execute(
        select(AuthChallenge).where(
            AuthChallenge.token_hash == hash_opaque_token(token),
            AuthChallenge.purpose == purpose,
        )
    )
    challenge = result.scalar_one_or_none()
    now = _utcnow()
    if challenge is None or _as_utc(challenge.expires_at) < now:
        raise AuthChallengeError()
    if challenge.used_at is not None:
        raise AuthChallengeError(used_at=_as_utc(challenge.used_at))

    user = await _get_active_user(challenge.email, db)
    if user is None:
        raise AicidError(
            401,
            "User not found",
            hint="The account this code was sent to no longer exists or is disabled; register again with POST /auth/register.",
            section=errors.EMAIL_AUTH,
        )

    await end_pre_proof_credentials(user, db)
    challenge.used_at = now
    # the operator just proved control of the email: publish registrations awaiting that proof
    await db.execute(
        update(Agent)
        .where(Agent.owner_id == user.id, Agent.moderation_status == MODERATION_PENDING_EMAIL)
        .values(moderation_status=None)
    )
    await db.commit()
    return user


def _build_browser_login_email(token: str, next_path: str) -> str:
    verify_url = f"{settings.APP_URL.rstrip('/')}/auth/verify?token={token}&next={next_path}"
    return (
        "Use this one-time link or code to open an authenticated AICID browser session.\n\n"
        f"Link: {verify_url}\n"
        f"Code: {token}\n\n"
        f"This login expires in {settings.AUTH_CHALLENGE_EXPIRE_MINUTES} minutes and can only be used once."
    )


def _render_login_page(
    request: Request,
    *,
    next_path: str,
    message: str | None = None,
    error: str | None = None,
    email: str = "",
    challenge_token: str | None = None,
    used_at: datetime | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "auth_login.html",
        {
            "next_path": next_path,
            "message": message,
            "error": error,
            "email": email,
            "challenge_token": challenge_token,
            "used_at": used_at,
        },
        status_code=status_code,
    )


def _set_browser_session_cookie(response: RedirectResponse, token: str) -> None:
    response.set_cookie(
        key=settings.SESSION_COOKIE_NAME,
        value=token,
        max_age=settings.BROWSER_SESSION_EXPIRE_MINUTES * 60,
        httponly=True,
        samesite="lax",
        secure=settings.ENVIRONMENT == "production",
        path="/",
    )


@router.post("/register", response_model=UserRead, status_code=status.HTTP_201_CREATED)
async def register(body: UserCreate, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(User).where(User.email == body.email))
    if result.scalar_one_or_none():
        raise AicidError(
            400,
            "Email already registered",
            hint="An account already exists for this e-mail; sign in to it instead: POST /auth/email/request with this e-mail sends a login code.",
            section=errors.EMAIL_AUTH,
        )
    user = User(
        email=body.email,
        hashed_password=hash_password(body.password),
        full_name=body.full_name,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


@router.post("/email/request", response_model=EmailLoginRequestResponse, status_code=status.HTTP_202_ACCEPTED)
async def request_email_login(body: EmailLoginRequest, db: AsyncSession = Depends(get_db)):
    detail = "If that operator email is registered, a one-time login code has been sent."
    expires_in_seconds = settings.AUTH_CHALLENGE_EXPIRE_MINUTES * 60

    user = await _get_active_user(body.email, db)
    if user is None:
        return EmailLoginRequestResponse(detail=detail, expires_in_seconds=expires_in_seconds)

    token = await _create_auth_challenge(email=user.email, purpose=AUTH_CHALLENGE_PURPOSE_API, db=db)

    body_text = (
        "Use this one-time code to authenticate to the AICID API.\n\n"
        f"Code: {token}\n\n"
        f"This code expires in {settings.AUTH_CHALLENGE_EXPIRE_MINUTES} minutes and can only be used once."
    )
    try:
        await run_in_threadpool(
            send_email,
            user.email,
            "Your AICID API login code",
            body_text,
        )
    except EmailDeliveryError:
        raise AicidError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            EMAIL_DELIVERY_FAILED_DETAIL,
            hint="The mail service did not confirm delivery; wait a minute and resend the same request.",
            section=errors.EMAIL_AUTH,
        )

    challenge_token = token if settings.ENVIRONMENT != "production" else None
    return EmailLoginRequestResponse(
        detail=detail,
        expires_in_seconds=expires_in_seconds,
        challenge_token=challenge_token,
    )


@router.post("/email/verify", response_model=PasswordlessToken)
async def verify_email_login(body: EmailLoginVerify, db: AsyncSession = Depends(get_db)):
    user = await _consume_auth_challenge(token=body.token, purpose=AUTH_CHALLENGE_PURPOSE_API, db=db)
    if body.new_password is not None:
        # only whoever reads the inbox chooses the password: the code was just spent
        user.hashed_password = await run_in_threadpool(hash_password, body.new_password)
        await db.commit()

    expires_in = settings.PASSWORDLESS_API_TOKEN_EXPIRE_MINUTES * 60
    return PasswordlessToken(
        access_token=create_access_token(
            user.email,
            expires_delta=timedelta(minutes=settings.PASSWORDLESS_API_TOKEN_EXPIRE_MINUTES),
            auth_method="email",
        ),
        expires_in_seconds=expires_in,
    )


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, next: str = Query("/manage")):
    return _render_login_page(request, next_path=_safe_next_path(next))


@router.post("/browser/request", response_class=HTMLResponse, status_code=status.HTTP_202_ACCEPTED)
async def request_browser_login(
    request: Request,
    email: str = Form(...),
    next: str = Form("/manage"),
    db: AsyncSession = Depends(get_db),
):
    next_path = _safe_next_path(next)
    detail = "If that operator email is registered, a one-time login email has been sent."
    user = await _get_active_user(email, db)

    challenge_token = None
    if user is not None:
        token = await _create_auth_challenge(email=user.email, purpose=AUTH_CHALLENGE_PURPOSE_BROWSER, db=db)
        try:
            await run_in_threadpool(
                send_email,
                user.email,
                "Your AICID browser login link",
                _build_browser_login_email(token, next_path),
            )
        except EmailDeliveryError:
            return _render_login_page(
                request,
                next_path=next_path,
                error=EMAIL_DELIVERY_FAILED_DETAIL,
                email=email,
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        if settings.ENVIRONMENT != "production":
            challenge_token = token

    return _render_login_page(
        request,
        next_path=next_path,
        message=detail,
        email=email,
        challenge_token=challenge_token,
        status_code=status.HTTP_202_ACCEPTED,
    )


@router.post("/browser/verify", response_class=RedirectResponse, status_code=303)
async def verify_browser_code(
    request: Request,
    token: str = Form(...),
    next: str = Form("/manage"),
    db: AsyncSession = Depends(get_db),
):
    next_path = _safe_next_path(next)
    try:
        user = await _consume_auth_challenge(token=token, purpose=AUTH_CHALLENGE_PURPOSE_BROWSER, db=db)
    except AuthChallengeError as exc:
        return _render_login_page(
            request,
            next_path=next_path,
            error="That login code is invalid or expired. Request a new one.",
            used_at=exc.used_at,
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    response = RedirectResponse(url=next_path, status_code=303)
    _set_browser_session_cookie(
        response,
        create_browser_session_token(
            user.email,
            expires_delta=timedelta(minutes=settings.BROWSER_SESSION_EXPIRE_MINUTES),
        ),
    )
    return response


@router.get("/verify", response_class=RedirectResponse, status_code=303)
async def verify_browser_link(
    request: Request,
    token: str = Query(...),
    next: str = Query("/manage"),
    db: AsyncSession = Depends(get_db),
):
    next_path = _safe_next_path(next)
    try:
        user = await _consume_auth_challenge(token=token, purpose=AUTH_CHALLENGE_PURPOSE_BROWSER, db=db)
    except AuthChallengeError as exc:
        return _render_login_page(
            request,
            next_path=next_path,
            error="That login link is invalid or expired. Request a new one.",
            used_at=exc.used_at,
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    response = RedirectResponse(url=next_path, status_code=303)
    _set_browser_session_cookie(
        response,
        create_browser_session_token(
            user.email,
            expires_delta=timedelta(minutes=settings.BROWSER_SESSION_EXPIRE_MINUTES),
        ),
    )
    return response


@router.post("/logout", response_class=RedirectResponse, status_code=303)
async def logout():
    response = RedirectResponse(url="/auth/login", status_code=303)
    response.delete_cookie(settings.SESSION_COOKIE_NAME, path="/")
    return response


@router.post("/token", response_model=Token)
async def login(form: OAuth2PasswordRequestForm = Depends(), db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(User).where(User.email == form.username))
    user = result.scalar_one_or_none()
    if not user or not user.hashed_password or not verify_password(form.password, user.hashed_password):
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            "Incorrect email or password",
            hint=(
                "This e-mail and password do not match an account with a password; accounts made by e-mail code "
                "have none: request a new code with POST /auth/email/request instead."
            ),
            section=errors.EMAIL_AUTH,
            headers={"WWW-Authenticate": "Bearer"},
        )
    return Token(
        access_token=create_access_token(user.email, auth_method="password"),
        refresh_token=create_refresh_token(user.email),
    )


@router.post("/refresh", response_model=Token)
async def refresh(body: TokenRefresh, db: AsyncSession = Depends(get_db)):
    email = decode_token(body.refresh_token, expected_type="refresh")
    if not email:
        raise AicidError(
            401,
            "Invalid or expired refresh token",
            hint="Send the refresh_token (not the access_token) from your last login; if it expired, request a new code with POST /auth/email/request.",
            section=errors.EMAIL_AUTH,
        )
    result = await db.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    if not user or not user.is_active:
        raise AicidError(
            401,
            "User not found",
            hint="The account of this refresh token no longer exists or is disabled; register again or request a new code with POST /auth/email/request.",
            section=errors.EMAIL_AUTH,
        )
    await ensure_issued_after_proof(body.refresh_token, user.email, db)
    return Token(
        access_token=create_access_token(user.email),
        refresh_token=create_refresh_token(user.email),
    )


@router.get("/me", response_model=UserRead)
async def me(current_user: User = Depends(get_current_user)):
    return current_user
