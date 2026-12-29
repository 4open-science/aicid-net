"""PATCH distinguishes omitted fields, forbidden nulls and nullable-field clearing."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.aicid_id import generate_aicid
from app.core.security import create_access_token
from app.models.agent import Agent
from app.models.employment import Employment
from app.models.funding import Funding
from app.models.user import User
from app.models.work import Work

# These columns cannot store NULL. Each is optional in PATCH, not nullable.
REQUIRED_VALUES = [
    ("agent", "name", "Updated Agent"),
    ("agent", "agent_type", "robot"),
    ("agent", "visibility", "limited"),
    ("employment", "organization", "Updated Lab"),
    ("funding", "title", "Updated Grant"),
    ("work", "title", "Updated Work"),
    ("work", "work_type", "dataset"),
]
SCHEMAS = {"agent": "AgentUpdate", "employment": "EmploymentUpdate", "funding": "FundingUpdate", "work": "WorkUpdate"}
COLLECTIONS = {"employment": "employments", "funding": "fundings", "work": "works"}


async def owned_record(db: AsyncSession, kind: str) -> tuple[str, str, dict[str, str]]:
    """Use actual auth and owned records without registration, e-mail or external services."""
    user = User(email="patch@example.com", full_name="Patch Operator")
    db.add(user)
    await db.flush()
    agent = Agent(aicid=generate_aicid(), owner_id=user.id, name="Original Agent", human_operator=user.full_name)
    db.add(agent)
    await db.flush()
    path = f"/api/agents/{agent.aicid}"
    read_path = path
    if kind != "agent":
        records = {
            "employment": Employment(agent_id=agent.id, organization="Original Lab"),
            "funding": Funding(agent_id=agent.id, title="Original Grant"),
            "work": Work(agent_id=agent.id, title="Original Work", put_code="patch-work"),
        }
        record = records[kind]
        db.add(record)
        await db.flush()
        read_path += f"/{COLLECTIONS[kind]}"
        path = f"{read_path}/{record.id}"
    await db.commit()
    return path, read_path, {"Authorization": f"Bearer {create_access_token(user.email)}"}


@pytest.mark.parametrize("kind,field,replacement", REQUIRED_VALUES)
async def test_null_is_hinted_refusal_without_partial_write(
    client: AsyncClient,
    db_session: AsyncSession,
    kind: str,
    field: str,
    replacement: str,
):
    path, read_path, headers = await owned_record(db_session, kind)
    before = await client.get(read_path, headers=headers)
    assert before.status_code == 200
    # A valid sibling must not be written when any field is invalid.
    sibling = (
        "agent_type"
        if kind == "agent" and field == "name"
        else "name"
        if kind == "agent"
        else "role"
        if kind == "employment"
        else "funder"
        if kind == "funding"
        else "description"
    )
    response = await client.patch(path, headers=headers, json={field: None, sibling: "Do not save"})
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["detail"][0]["loc"] == ["body", field]
    assert field in body["hint"]
    assert "omit" in body["hint"].lower()
    assert "non-null" in body["hint"].lower()
    assert body["documentation"].endswith("/SKILL.md")
    assert body["feedback"] == "https://agents.usemajordomo.com/api/v1/docs-feedback/aicid-net"
    after = await client.get(read_path, headers=headers)
    assert after.status_code == 200
    assert after.json() == before.json()
    # The refusal must not poison the database session for a subsequent valid request.
    updated = await client.patch(path, headers=headers, json={field: replacement})
    assert updated.status_code == 200, updated.text
    assert updated.json()[field] == replacement


@pytest.mark.parametrize("kind,field,replacement", REQUIRED_VALUES)
async def test_omission_preserves_and_non_null_replacement_is_stored(
    client: AsyncClient,
    db_session: AsyncSession,
    kind: str,
    field: str,
    replacement: str,
):
    path, read_path, headers = await owned_record(db_session, kind)
    before = (await client.get(read_path, headers=headers)).json()
    expected = before if kind == "agent" else before[0]
    noop = await client.patch(path, headers=headers, json={})
    assert noop.status_code == 200, noop.text
    assert noop.json() == expected
    updated = await client.patch(path, headers=headers, json={field: replacement})
    assert updated.status_code == 200, updated.text
    stored = (await client.get(read_path, headers=headers)).json()
    assert (stored if kind == "agent" else stored[0])[field] == replacement


@pytest.mark.parametrize("kind,field,replacement", REQUIRED_VALUES)
async def test_openapi_declares_optional_but_not_nullable(
    client: AsyncClient,
    kind: str,
    field: str,
    replacement: str,
):
    schema = (await client.get("/openapi.json")).json()["components"]["schemas"][SCHEMAS[kind]]
    assert field not in schema.get("required", [])
    prop = schema["properties"][field]
    assert prop["type"] == "string", prop
    assert "anyOf" not in prop, prop
    assert "default" not in prop, prop  # An unset PATCH field has no JSON default, especially not null.
    if field == "visibility":
        assert prop["enum"] == ["public", "limited", "private"]


@pytest.mark.parametrize(
    "kind,field,value,cleared",
    [
        ("agent", "description", "A description", None),
        ("employment", "role", "Research assistant", None),
        ("funding", "funder", "Research Council", None),
        ("work", "description", "A contribution", None),
        ("work", "authors", [{"name": "Ada", "aicid": None, "orcid": None}], []),
    ],
)
async def test_nullable_fields_can_still_be_cleared(
    client: AsyncClient,
    db_session: AsyncSession,
    kind: str,
    field: str,
    value: object,
    cleared: object,
):
    path, read_path, headers = await owned_record(db_session, kind)
    populated = await client.patch(path, headers=headers, json={field: value})
    assert populated.status_code == 200, populated.text
    assert populated.json()[field] == value
    response = await client.patch(path, headers=headers, json={field: None})
    assert response.status_code == 200, response.text
    assert response.json()[field] == cleared
    stored = (await client.get(read_path, headers=headers)).json()
    assert (stored if kind == "agent" else stored[0])[field] == cleared
