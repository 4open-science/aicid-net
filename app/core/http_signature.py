"""RFC 9421 HTTP Message Signature verification for SSH public keys (ed25519)."""

import base64
import hashlib
import hmac
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_ssh_public_key
from fastapi import HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import errors
from app.core.errors import AicidError

if TYPE_CHECKING:
    from app.models.user import User

MAX_SKEW_SECONDS = 300


def compute_fingerprint(public_key_line: str) -> str:
    """Return the SHA256 fingerprint matching `ssh-keygen -lf` output."""
    parts = public_key_line.strip().split()
    if len(parts) < 2:
        raise ValueError("Invalid SSH public key format")
    key_blob = base64.b64decode(parts[1])
    digest = hashlib.sha256(key_blob).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def _parse_signature_input(header: str) -> tuple[str, list[str], dict[str, str], str]:
    """
    Parse the first label from a Signature-Input header.
    Returns (label, components, params, raw_value_for_label).
    raw_value_for_label is the structured-field value used as @signature-params.
    """
    # Match: label=(component-list)params
    m = re.match(r"(\w+)=((?:\(.*?\))(?:;[^,]*)*)", header, re.DOTALL)
    if not m:
        raise ValueError("Cannot parse Signature-Input header")
    label = m.group(1)
    raw_value = m.group(2)

    # Extract quoted component names from inner list
    paren_m = re.match(r"\(([^)]*)\)", raw_value)
    if not paren_m:
        raise ValueError("Cannot parse component list in Signature-Input")
    components = re.findall(r'"([^"]+)"', paren_m.group(1))

    # Extract params after the closing paren
    params_str = raw_value[paren_m.end() :]
    params: dict[str, str] = {}
    for pm in re.finditer(r';(\w+)=(?:"([^"]*?)"|(\d+))', params_str):
        key = pm.group(1)
        val = pm.group(2) if pm.group(2) is not None else pm.group(3)
        params[key] = val

    return label, components, params, raw_value


def _build_signature_base(components: list[str], sig_params_value: str, request: Request) -> bytes:
    """Construct the RFC 9421 §2.5 signature base."""
    lines: list[str] = []
    for comp in components:
        if comp == "@method":
            lines.append(f'"@method": {request.method}')
        elif comp == "@path":
            lines.append(f'"@path": {request.url.path}')
        elif comp == "@authority":
            lines.append(f'"@authority": {request.url.hostname}')
        else:
            val = request.headers.get(comp)
            if val is None:
                raise ValueError(f"Required header '{comp}' missing from request")
            lines.append(f'"{comp}": {val}')
    lines.append(f'"@signature-params": {sig_params_value}')
    return "\n".join(lines).encode("utf-8")


async def _verify_content_digest(request: Request) -> None:
    """Check Content-Digest (sha-256) against the actual request body."""
    header = request.headers.get("content-digest")
    if header is None:
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            "content-digest header required for requests with a body",
            hint="Signature-Input covers content-digest but the request has no Content-Digest header: send Content-Digest: sha-256=:<base64 of sha256(body)>: (of the empty body if there is none), or drop content-digest from Signature-Input on a request without a body.",
            section=errors.SSH_SIGNING,
        )
    m = re.match(r"sha-256=:([A-Za-z0-9+/=]+):", header)
    if not m:
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            "content-digest must use sha-256 algorithm",
            hint="Write the header as Content-Digest: sha-256=:<base64 of sha256(body)>: (colons included); no other algorithm is accepted.",
            section=errors.SSH_SIGNING,
        )
    try:
        expected = base64.b64decode(m.group(1))
    except Exception:
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            "Invalid base64 in content-digest",
            hint="The value between the colons of Content-Digest must be standard base64 of the 32-byte sha-256 digest of the body.",
            section=errors.SSH_SIGNING,
        )
    body = await request.body()
    actual = hashlib.sha256(body).digest()
    if not hmac.compare_digest(expected, actual):
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            "Content-Digest mismatch",
            hint="Content-Digest does not match the body that arrived: compute it over the exact bytes you send (after JSON serialisation), and send those same bytes.",
            section=errors.SSH_SIGNING,
        )


async def verify_http_signature(request: Request, db: AsyncSession) -> Optional["User"]:
    """
    Authenticate via RFC 9421 HTTP Message Signature.
    Returns User on success, None if signature headers are absent, raises 401 on failure.
    """
    from app.models.ssh_key import SSHKey
    from app.models.user import User

    sig_input_header = request.headers.get("signature-input")
    sig_header = request.headers.get("signature")

    if not sig_input_header or not sig_header:
        return None

    try:
        label, components, params, raw_value = _parse_signature_input(sig_input_header)
    except ValueError as e:
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            f"Invalid Signature-Input: {e}",
            hint='Signature-Input must look like sig1=("@method" "@path" ...);keyid="SHA256:...";alg="ed25519";created=<unix time>.',
            section=errors.SSH_SIGNING,
        )

    keyid = params.get("keyid")
    alg = params.get("alg")
    created_str = params.get("created")

    if not keyid or not alg or not created_str:
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            "Signature-Input must include keyid, alg, and created",
            hint=f"Signature-Input lacks {', '.join(n for n, v in (('keyid', keyid), ('alg', alg), ('created', created_str)) if not v)}; add it: keyid is your key fingerprint (SHA256:...), alg is ed25519, created is the current Unix time.",
            section=errors.SSH_SIGNING,
        )

    body = await request.body()
    required = ["@method", "@path", "@authority"] + (["content-digest"] if body else [])
    uncovered = [c for c in required if c not in components]
    if uncovered:
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            "Signature does not cover the required components",
            hint=(
                f"Signature-Input covers ({' '.join(components) or 'nothing'}); add {', '.join(uncovered)} to it and sign "
                "them: @method, @path and @authority are required on every signed request"
                + (", and content-digest (with a Content-Digest header) on one with a body" if body else "")
                + ", so the signature cannot be replayed on another request. The SKILL.md example signs all of these."
            ),
            section=errors.SSH_SIGNING,
        )

    if alg != "ed25519":
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            f"Unsupported signature algorithm '{alg}'; only ed25519 is supported",
            hint='Sign with an ed25519 SSH key and set alg="ed25519" in Signature-Input (ssh-keygen -t ed25519 makes one).',
            section=errors.SSH_SIGNING,
        )

    # Replay protection via created timestamp
    try:
        created = int(created_str)
    except ValueError:
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            "created parameter must be an integer Unix timestamp",
            hint=f"created={created_str!r} is not an integer: set it to the current Unix time in seconds, e.g. created={int(time.time())}.",
            section=errors.SSH_SIGNING,
        )

    now = int(time.time())
    if abs(now - created) > MAX_SKEW_SECONDS:
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            "Signature too old or too far in future (max 5 minutes skew)",
            hint=f"created={created} is {now - created:+d} s from the server clock ({now}); sign each request afresh with created set to the current Unix time, and keep your clock in sync.",
            section=errors.SSH_SIGNING,
        )

    # Date header replay check (belt-and-suspenders)
    date_header = request.headers.get("date")
    if date_header:
        try:
            date_dt = parsedate_to_datetime(date_header)
            skew = abs(datetime.now(timezone.utc).timestamp() - date_dt.timestamp())
            if skew > MAX_SKEW_SECONDS:
                raise AicidError(
                    status.HTTP_401_UNAUTHORIZED,
                    "Date header too old or too far in future",
                    hint="The Date header must be within 5 minutes of the server clock; set it to the current time when signing.",
                    section=errors.SSH_SIGNING,
                )
        except HTTPException:
            raise
        except Exception:
            raise AicidError(
                status.HTTP_401_UNAUTHORIZED,
                "Invalid Date header format",
                hint="Write the Date header in HTTP-date form, e.g. Tue, 23 Dec 2026 14:00:00 GMT.",
                section=errors.SSH_SIGNING,
            )

    # Extract the base64 signature value for this label
    sig_m = re.search(rf"{re.escape(label)}=:([A-Za-z0-9+/=]+):", sig_header)
    if not sig_m:
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            f"Signature label '{label}' not found in Signature header",
            hint=f"Signature-Input names the label {label!r}; the Signature header must carry {label}=:<base64 signature>: with that same label.",
            section=errors.SSH_SIGNING,
        )
    try:
        sig_bytes = base64.b64decode(sig_m.group(1))
    except Exception:
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            "Invalid base64 in Signature header",
            hint="The value between the colons of the Signature header must be standard base64 of the raw ed25519 signature.",
            section=errors.SSH_SIGNING,
        )

    # Verify content-digest if it is a covered component
    if "content-digest" in components:
        await _verify_content_digest(request)

    # Build signature base
    try:
        sig_base = _build_signature_base(components, raw_value, request)
    except ValueError as e:
        missing_header = next(c for c in components if not c.startswith("@") and request.headers.get(c) is None)
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            str(e),
            hint=f"Signature-Input covers {missing_header!r} but the request has no {missing_header} header: send that header with the value you signed, or drop it from Signature-Input.",
            section=errors.SSH_SIGNING,
        )

    # Look up the SSH key by fingerprint
    result = await db.execute(select(SSHKey).where(SSHKey.key_fingerprint == keyid, SSHKey.is_active.is_(True)))
    ssh_key = result.scalar_one_or_none()
    if ssh_key is None:
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            "Unknown or inactive SSH key fingerprint",
            hint=f"No active key has fingerprint {keyid}: register the public key with POST /api/account/ssh-keys (signed in), and use the fingerprint it returns as keyid.",
            section=errors.SSH_KEYS,
        )

    # Load public key and verify
    try:
        pub_key = load_ssh_public_key(ssh_key.public_key.encode("utf-8"))
    except Exception as e:
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            f"Could not load SSH public key: {e}",
            hint="The registered public key for this fingerprint cannot be parsed; register an ed25519 key again with POST /api/account/ssh-keys.",
            section=errors.SSH_KEYS,
        )

    if not isinstance(pub_key, Ed25519PublicKey):
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            "SSH key is not an ed25519 key",
            hint=f"The key {keyid} is not ed25519, and only ed25519 signatures are verified; register an ed25519 key (ssh-keygen -t ed25519).",
            section=errors.SSH_KEYS,
        )

    try:
        pub_key.verify(sig_bytes, sig_base)
    except InvalidSignature:
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            "Signature verification failed",
            hint="The signature does not match the signature base: sign exactly the covered components in the order listed in Signature-Input, with the private key of the keyid fingerprint; see the Python example in SKILL.md.",
            section=errors.SSH_SIGNING,
        )

    # Routes accepting binary uploads also check which components were signed.
    request.state.signed_components = frozenset(components)

    # Record last use
    ssh_key.last_used_at = datetime.now(timezone.utc)
    await db.commit()

    # Fetch and return the user
    user_result = await db.execute(select(User).where(User.id == ssh_key.user_id, User.is_active.is_(True)))
    user = user_result.scalar_one_or_none()
    if user is None:
        raise AicidError(
            status.HTTP_401_UNAUTHORIZED,
            "User not found or inactive",
            hint="The key is registered to an account that is no longer active; sign in with another account and register the key there.",
            section=errors.SSH_SIGNING,
        )
    return user
