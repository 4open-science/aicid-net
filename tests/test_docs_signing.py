"""The request-signing example of docs/SKILL.md, run as written, signs requests the API accepts."""

import base64
import re
import struct
import sys
import types
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from httpx import AsyncClient

SKILL = (Path(__file__).resolve().parent.parent / "docs" / "SKILL.md").read_text(encoding="utf-8")


def _ssh_string(data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + data


class _AgentKey:
    """What paramiko.Agent().get_keys() yields for an ed25519 key, backed by an in-memory key."""

    def __init__(self) -> None:
        self.private = Ed25519PrivateKey.generate()
        self.line = self.private.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()

    def asbytes(self) -> bytes:
        return base64.b64decode(self.line.split()[1])

    def sign_ssh_data(self, data: bytes) -> bytes:
        return _ssh_string(b"ssh-ed25519") + _ssh_string(self.private.sign(data))


@pytest.fixture
def documented_signer(monkeypatch):
    """The SKILL.md signing block, executed with a stand-in paramiko whose agent holds one key."""
    key = _AgentKey()
    fake = types.ModuleType("paramiko")
    fake.Agent = lambda: types.SimpleNamespace(get_keys=lambda: [key])  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "paramiko", fake)
    block = next(
        m.group(1)
        for m in re.finditer(r"^```python\n(.*?)^```", SKILL, re.S | re.M)
        if "def sign_request" in m.group(1)
    )
    namespace: dict = {}
    exec(compile(block, "SKILL.md signing example", "exec"), namespace)
    return key, namespace


@pytest.mark.asyncio
async def test_documented_signature_is_accepted(client: AsyncClient, auth_headers: dict, documented_signer):
    key, ns = documented_signer
    resp = await client.post(
        "/api/account/ssh-keys", headers=auth_headers, json={"label": "doc", "public_key": key.line}
    )
    assert resp.status_code == 201, resp.text
    ns["KEYID"] = resp.json()["key_fingerprint"]

    signed = await client.get("/api/agents", headers=ns["sign_request"]("GET", "/api/agents", "test"))
    assert signed.status_code == 200, signed.text

    agent = await client.post(
        "/api/agents",
        headers=auth_headers,
        json={"name": "Doc Bot", "human_operator": "Jane Smith", "agent_type": "autonomous_agent"},
    )
    assert agent.status_code == 201, agent.text
    path = f"/api/agents/{agent.json()['aicid']}"
    body = b'{"name": "MyAgent v2"}'
    headers = ns["sign_request"]("PATCH", path, "test", body) | {"Content-Type": "application/json"}
    patched = await client.patch(path, content=body, headers=headers)
    assert patched.status_code == 200, patched.text
    assert patched.json()["name"] == "MyAgent v2"

    tampered = await client.patch(path, content=b'{"name": "Swapped"}', headers=headers)
    assert tampered.status_code == 401
