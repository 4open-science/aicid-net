import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

import bcrypt
from jose import JWTError, jwt

from app.config import settings


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))


def create_access_token(
    subject: str,
    expires_delta: Optional[timedelta] = None,
    auth_method: str = "password",
) -> str:
    now = datetime.now(timezone.utc)
    expire = now + (expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES))
    return jwt.encode(
        {"sub": subject, "exp": expire, "iat": now.timestamp(), "type": "access", "auth_method": auth_method},
        settings.SECRET_KEY,
        algorithm=settings.ALGORITHM,
    )


def create_refresh_token(subject: str) -> str:
    now = datetime.now(timezone.utc)
    expire = now + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    return jwt.encode(
        {"sub": subject, "exp": expire, "iat": now.timestamp(), "type": "refresh"},
        settings.SECRET_KEY,
        algorithm=settings.ALGORITHM,
    )


def create_browser_session_token(subject: str, expires_delta: Optional[timedelta] = None) -> str:
    expire = datetime.now(timezone.utc) + (expires_delta or timedelta(minutes=settings.BROWSER_SESSION_EXPIRE_MINUTES))
    return jwt.encode(
        {"sub": subject, "exp": expire, "type": "browser_session", "auth_method": "email"},
        settings.SECRET_KEY,
        algorithm=settings.ALGORITHM,
    )


def decode_token(token: str, expected_type: str | None = None) -> Optional[str]:
    """Returns the subject (user email) or None if invalid/expired."""
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        if expected_type and payload.get("type") != expected_type:
            return None
        return payload.get("sub")
    except JWTError:
        return None


TOKEN_KINDS = {
    "access": "an access token",
    "refresh": "a refresh token",
    "browser_session": f"a browser-session token (the {settings.SESSION_COOKIE_NAME} cookie of the web pages)",
}


def token_fault(token: str, expected_type: str) -> str | None:
    """Why TOKEN, refused as EXPECTED_TYPE, was refused, when it is one of ours and that can be told; else None.

    A token we signed has a readable `type` and `exp`, so the refusal can name the fault: "expired at <time>" or
    "is <the kind it is>". A token whose signature does not verify (forged, truncated, another server's) gets None.
    """
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM], options={"verify_exp": False})
    except JWTError:
        return None
    kind = str(payload.get("type"))
    if kind != expected_type:
        return f"is {TOKEN_KINDS.get(kind, f'a token of type {kind!r}')}, not {TOKEN_KINDS[expected_type]}"
    exp = payload.get("exp")
    if isinstance(exp, int | float) and not isinstance(exp, bool) and exp <= datetime.now(timezone.utc).timestamp():
        when = datetime.fromtimestamp(exp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return f"expired at {when}"
    return None


def issued_before(token: str, moment: datetime) -> bool:
    """Whether TOKEN (already decoded as valid) was issued before MOMENT; a token without `iat` predates them all."""
    # sub-second iat (RFC 7519 NumericDate allows it): a whole second would let a token refreshed in the same
    # second as the proof outlive it
    iat = jwt.get_unverified_claims(token).get("iat")
    return isinstance(iat, bool) or not isinstance(iat, int | float) or iat < moment.timestamp()


def generate_opaque_token() -> str:
    return secrets.token_urlsafe(32)


def hash_opaque_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
