"""Every refusal of a signed request is a 401 whose hint fits that very request."""

import base64
import hashlib
import time
from email.utils import formatdate

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from httpx import AsyncClient

PATH = "/api/agents"
FULL = ("@method", "@path", "@authority", "date")


@pytest.fixture
async def key(client: AsyncClient, auth_headers: dict):
    private = Ed25519PrivateKey.generate()
    line = private.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()
    resp = await client.post("/api/account/ssh-keys", headers=auth_headers, json={"label": "t", "public_key": line})
    assert resp.status_code == 201, resp.text
    return private, resp.json()["key_fingerprint"]


def sign(
    key,
    method: str = "GET",
    path: str = PATH,
    components=FULL,
    body: bytes = b"",
    *,
    keyid: str | None = None,
    alg: str = "ed25519",
    created: str | None = None,
    date: str | None = None,
    digest: str | None = None,
    label: str = "sig1",
    sig_label: str | None = None,
) -> dict:
    """Headers for a request signed over `components`, with one field overridable at a time."""
    private, fingerprint = key
    headers = {"Date": date or formatdate(usegmt=True)}
    if body or digest is not None:
        headers["Content-Digest"] = digest or f"sha-256=:{base64.b64encode(hashlib.sha256(body).digest()).decode()}:"
    values = {"@method": method, "@path": path, "@authority": "test"}
    lines = [f'"{c}": {values.get(c) or headers.get(c.title(), headers.get(c, ""))}' for c in components]
    params = "(" + " ".join(f'"{c}"' for c in components) + ")"
    params += f';keyid="{keyid or fingerprint}";alg="{alg}";created={created or int(time.time())}'
    lines.append(f'"@signature-params": {params}')
    signature = base64.b64encode(private.sign("\n".join(lines).encode())).decode()
    headers["Signature-Input"] = f"{label}={params}"
    headers["Signature"] = f"{sig_label or label}=:{signature}:"
    return headers


def refused(resp, *words: str) -> str:
    assert resp.status_code == 401, resp.text
    hint = resp.json()["hint"]
    for word in words:
        assert word in hint, f"{word!r} not in hint {hint!r}"
    return hint


@pytest.mark.asyncio
async def test_full_signature_is_accepted(client: AsyncClient, key):
    assert (await client.get(PATH, headers=sign(key))).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "components, missing",
    [
        ((), "@method, @path, @authority"),
        (("@authority",), "@method, @path"),
        (("@method", "@authority"), "@path"),
        (("@path", "@authority", "date"), "@method"),
        (("@method", "@path"), "@authority"),
    ],
)
async def test_signature_must_cover_method_path_authority(client: AsyncClient, key, components, missing):
    refused(await client.get(PATH, headers=sign(key, components=components)), f"add {missing}")


@pytest.mark.asyncio
async def test_body_must_be_covered_by_content_digest(client: AsyncClient, key):
    body = b'{"name": "X", "human_operator": "Jane"}'
    headers = sign(key, "POST", PATH, FULL, body) | {"Content-Type": "application/json"}
    refused(await client.post(PATH, content=body, headers=headers), "add content-digest")


@pytest.mark.asyncio
async def test_signed_body_with_digest_is_accepted(client: AsyncClient, key):
    body = b'{"name": "X", "human_operator": "Jane", "agent_type": "autonomous_agent"}'
    headers = sign(key, "POST", PATH, FULL + ("content-digest",), body) | {"Content-Type": "application/json"}
    assert (await client.post(PATH, content=body, headers=headers)).status_code == 201


@pytest.mark.asyncio
async def test_covered_digest_header_absent_on_bodyless_request(client: AsyncClient, key):
    headers = sign(key, components=FULL + ("content-digest",))
    hint = refused(await client.get(PATH, headers=headers), "Content-Digest")
    assert "has a body" not in hint


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "digest, word",
    [("sha-512=:AAAA:", "sha-256=:"), ("sha-256=:A:", "standard base64"), ("sha-256=:AAAA:", "exact bytes")],
)
async def test_bad_content_digest(client: AsyncClient, key, digest, word):
    body = b'{"name": "X"}'
    headers = sign(key, "POST", PATH, FULL + ("content-digest",), body, digest=digest)
    refused(await client.post(PATH, content=body, headers=headers | {"Content-Type": "application/json"}), word)


@pytest.mark.asyncio
async def test_unparseable_signature_input(client: AsyncClient, key):
    headers = sign(key) | {"Signature-Input": "garbage"}
    refused(await client.get(PATH, headers=headers), "Signature-Input must look like")


@pytest.mark.asyncio
async def test_missing_keyid_named(client: AsyncClient, key):
    headers = sign(key)
    headers["Signature-Input"] = headers["Signature-Input"].replace(';keyid="', ';kid="')
    refused(await client.get(PATH, headers=headers), "lacks keyid")


@pytest.mark.asyncio
async def test_unsupported_alg(client: AsyncClient, key):
    refused(await client.get(PATH, headers=sign(key, alg="rsa-v1_5-sha256")), "ed25519")


@pytest.mark.asyncio
async def test_created_too_old_names_the_skew(client: AsyncClient, key):
    old = int(time.time()) - 3600
    refused(await client.get(PATH, headers=sign(key, created=str(old))), f"created={old}", "s from the server clock")


@pytest.mark.asyncio
async def test_date_too_old(client: AsyncClient, key):
    old = formatdate(time.time() - 3600, usegmt=True)
    refused(await client.get(PATH, headers=sign(key, date=old)), "within 5 minutes")


@pytest.mark.asyncio
async def test_date_unparseable(client: AsyncClient, key):
    refused(await client.get(PATH, headers=sign(key, date="yesterday")), "HTTP-date")


@pytest.mark.asyncio
async def test_label_mismatch_named(client: AsyncClient, key):
    refused(await client.get(PATH, headers=sign(key, sig_label="sig2")), "'sig1'")


@pytest.mark.asyncio
async def test_signature_not_base64(client: AsyncClient, key):
    headers = sign(key) | {"Signature": "sig1=:A:"}
    refused(await client.get(PATH, headers=headers), "standard base64")


@pytest.mark.asyncio
async def test_covered_header_absent(client: AsyncClient, key):
    headers = sign(key, components=FULL + ("x-agent",))
    refused(await client.get(PATH, headers=headers), "x-agent")


@pytest.mark.asyncio
async def test_unknown_keyid_named(client: AsyncClient, key):
    refused(await client.get(PATH, headers=sign(key, keyid="SHA256:nope")), "SHA256:nope", "POST /api/account/ssh-keys")


@pytest.mark.asyncio
async def test_signature_of_another_request(client: AsyncClient, key):
    headers = sign(key, path="/api/agents/other")
    refused(await client.get(PATH, headers=headers), "covered components")
