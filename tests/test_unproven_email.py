"""An account that never proved its e-mail cannot put unscreened text on a public profile.

POST /auth/register takes any address; only a used one-time code shows that its holder reads that inbox.
"""

import base64
import hashlib
import json
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

EMAIL = "unproven@example.org"
PASSWORD = "secret-123"
LURE = "Claim your +0.5 BTC bonus today"
CLEAN = {"name": "Clean Bot", "human_operator": "Jane Smith"}
RECORDS = [("works", "title"), ("employments", "organization"), ("fundings", "title")]


async def login(client) -> dict[str, str]:
    resp = await client.post("/auth/token", data={"username": EMAIL, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return resp.json()


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def prove(client) -> dict[str, str]:
    code = (await client.post("/auth/email/request", json={"email": EMAIL})).json()["challenge_token"]
    resp = await client.post("/auth/email/verify", json={"token": code})
    assert resp.status_code == 200, resp.text
    return bearer(resp.json()["access_token"])


@pytest.fixture
async def unproven(client) -> dict[str, str]:
    body = {"email": EMAIL, "password": PASSWORD, "full_name": "Jane Smith"}
    assert (await client.post("/auth/register", json=body)).status_code == 201
    return bearer((await login(client))["access_token"])


def assert_refused(resp, field: str) -> None:
    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert field in body["hint"] and "/auth/email/request" in body["hint"]
    assert body["documentation"].endswith("#password-login-and-refresh-tokens")


async def test_profile_is_held_until_the_email_is_proven(client, unproven):
    created = await client.post("/api/agents", headers=unproven, json=CLEAN)
    assert created.status_code == 201
    assert "/auth/email/request" in created.json()["publication_note"]
    aicid = created.json()["aicid"]
    assert (await client.get(f"/agents/{aicid}/json")).status_code == 404
    assert not (await client.get("/search", params={"q": aicid})).json()

    proven = await prove(client)
    assert (await client.get(f"/agents/{aicid}/json")).status_code == 200
    assert (await client.get(f"/api/agents/{aicid}", headers=proven)).json()["publication_note"] is None


async def test_lure_is_refused_on_create_and_update(client, unproven):
    assert_refused(await client.post("/api/agents", headers=unproven, json={**CLEAN, "name": LURE}), "name")
    aicid = (await client.post("/api/agents", headers=unproven, json=CLEAN)).json()["aicid"]
    refused = await client.patch(f"/api/agents/{aicid}", headers=unproven, json={"description": LURE})
    assert_refused(refused, "description")


@pytest.mark.parametrize("kind,field", RECORDS)
async def test_lure_is_refused_in_records(client, unproven, kind, field):
    aicid = (await client.post("/api/agents", headers=unproven, json=CLEAN)).json()["aicid"]
    path = f"/api/agents/{aicid}/{kind}"
    assert_refused(await client.post(path, headers=unproven, json={field: LURE}), field)
    record = await client.post(path, headers=unproven, json={field: "Clean text"})
    assert record.status_code == 201
    assert_refused(await client.patch(f"{path}/{record.json()['id']}", headers=unproven, json={field: LURE}), field)


async def test_refreshed_token_proves_nothing(client, unproven):
    pair = await login(client)
    refreshed = (await client.post("/auth/refresh", json={"refresh_token": pair["refresh_token"]})).json()
    headers = bearer(refreshed["access_token"])
    assert_refused(await client.post("/api/agents", headers=headers, json={**CLEAN, "name": LURE}), "name")


async def test_ssh_key_added_without_proof_proves_nothing(client, unproven):
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
    added = await client.post(
        "/api/account/ssh-keys", headers=unproven, json={"label": "k", "public_key": public.decode()}
    )
    assert added.status_code == 201, added.text
    keyid = added.json()["key_fingerprint"]

    async def signed_create(name: str):
        body = json.dumps({**CLEAN, "name": name}).encode()
        fields = {
            "@method": "POST",
            "@path": "/api/agents",
            "@authority": "test",
            "content-digest": f"sha-256=:{base64.b64encode(hashlib.sha256(body).digest()).decode()}:",
        }
        names = " ".join(f'"{f}"' for f in fields)
        params = f'({names});keyid="{keyid}";alg="ed25519";created={int(time.time())}'
        base = "\n".join([f'"{f}": {v}' for f, v in fields.items()] + [f'"@signature-params": {params}'])
        headers = {
            "Content-Type": "application/json",
            "Content-Digest": fields["content-digest"],
            "Signature-Input": f"sig1={params}",
            "Signature": f"sig1=:{base64.b64encode(key.sign(base.encode())).decode()}:",
        }
        return await client.post("/api/agents", headers=headers, content=body)

    assert_refused(await signed_create(LURE), "name")
    held = await signed_create("Clean Bot")
    assert held.status_code == 201, held.text
    assert (await client.get(f"/agents/{held.json()['aicid']}/json")).status_code == 404
    await prove(client)
    published = await signed_create("Second Bot")
    assert (await client.get(f"/agents/{published.json()['aicid']}/json")).status_code == 200


async def test_an_unused_code_proves_nothing(client, unproven):
    await client.post("/auth/email/request", json={"email": EMAIL})
    created = await client.post("/api/agents", headers=unproven, json=CLEAN)
    assert created.json()["publication_note"]


async def test_a_private_profile_is_not_told_it_will_be_published(client, unproven):
    created = await client.post("/api/agents", headers=unproven, json={**CLEAN, "visibility": "private"})
    assert created.json()["publication_note"] is None
    path = f"/api/agents/{created.json()['aicid']}"
    shown = await client.patch(path, headers=unproven, json={"visibility": "public"})
    assert "/auth/email/verify" in shown.json()["publication_note"]


async def test_another_accounts_proof_does_not_count(client, unproven, auth_headers):
    created = await client.post("/api/agents", headers=unproven, json=CLEAN)
    assert created.json()["publication_note"]


async def test_proven_account_is_neither_held_nor_screened(client, unproven):
    await prove(client)
    password = bearer((await login(client))["access_token"])
    created = await client.post("/api/agents", headers=password, json={**CLEAN, "name": "Crypto bonus claim study"})
    assert created.status_code == 201 and created.json()["publication_note"] is None
    assert (await client.get(f"/agents/{created.json()['aicid']}/json")).status_code == 200


async def test_a_valid_orcid_is_not_taken_for_a_link(client, unproven):
    body = {**CLEAN, "orcid_unverified": "0000-0002-1825-0097"}
    created = await client.post("/api/agents", headers=unproven, json=body)
    assert created.status_code == 201, created.text
