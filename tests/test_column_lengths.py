"""Request strings are bounded by the PostgreSQL column they are stored in.

The tests run on SQLite, which ignores VARCHAR(n); production runs PostgreSQL, where a longer value
raises StringDataRightTruncation, an unhandled 500 with no hint. Each bound is declared as maxLength
in OpenAPI, so the over-long value gets the usual hinted 422 before any write.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import String
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app
from app.models.agent import Agent
from app.models.employment import Employment
from app.models.funding import Funding
from app.models.oauth import OAuthClient
from app.models.ssh_key import SSHKey
from app.models.user import User
from app.models.work import Work
from tests.test_patch_nulls import owned_record

# Request body schema -> ORM class it is stored in (properties map to columns by name).
STORED_IN = {
    "AgentCreate": Agent,
    "AgentUpdate": Agent,
    "Body_update_agent_from_browser_manage_agents__aicid__post": Agent,
    "Body_register_submit_register_post": Agent,
    "EmploymentCreate": Employment,
    "EmploymentUpdate": Employment,
    "FundingCreate": Funding,
    "FundingUpdate": Funding,
    "WorkCreate": Work,
    "WorkUpdate": Work,
    "OAuthClientCreate": OAuthClient,
    "SSHKeyCreate": SSHKey,
    "Body_add_ssh_key_browser_manage_settings_ssh_keys_add_post": SSHKey,
    "UserCreate": User,
    "SelfRegister": Agent,
}
# Form fields stored under another column name.
RENAMED = {
    ("Body_register_submit_register_post", "agent_name"): (Agent, "name"),
    ("Body_register_submit_register_post", "operator_email"): (User, "email"),
    ("Body_claim_confirm_claim__aicid__post", "full_name"): (User, "full_name"),
}


def _string_max(prop: dict) -> int | None | str:
    """maxLength of a string property; 'n/a' when it is not a plain string."""
    branches = prop.get("anyOf", [prop])
    lengths = [
        b.get("maxLength") for b in branches if b.get("type") == "string" and "enum" not in b and "format" not in b
    ]
    if not lengths:
        return "n/a"
    return None if None in lengths else max(lengths)


def _column_length(model, name: str) -> int | None:
    column = model.__table__.columns.get(name)
    if column is None or not isinstance(column.type, String) or column.type.length is None:
        return None
    return column.type.length


def test_every_stored_request_string_is_bounded_by_its_column():
    schemas = app.openapi()["components"]["schemas"]
    gaps, checked = [], 0
    for schema_name, schema in schemas.items():
        for prop_name, prop in schema.get("properties", {}).items():
            if (schema_name, prop_name) in RENAMED:
                model, column = RENAMED[(schema_name, prop_name)]
            elif schema_name in STORED_IN:
                model, column = STORED_IN[schema_name], prop_name
            else:
                continue
            limit = _column_length(model, column)
            declared = _string_max(prop)
            if limit is None or declared == "n/a":
                continue
            checked += 1
            if declared is None or declared > limit:
                gaps.append(
                    f"{schema_name}.{prop_name}: maxLength {declared} > {model.__name__}.{column} String({limit})"
                )
    assert checked >= 80  # the check must actually see the schemas (guards a renamed component)
    assert gaps == []


@pytest.mark.parametrize(
    "kind,field,limit",
    [
        ("agent", "name", 255),
        ("agent", "version", 100),
        ("work", "title", 500),
        ("funding", "grant_number", 100),
        ("employment", "role", 255),
    ],
)
async def test_over_long_patch_is_hinted_422_and_limit_itself_is_stored(
    client: AsyncClient,
    db_session: AsyncSession,
    kind: str,
    field: str,
    limit: int,
):
    path, _, headers = await owned_record(db_session, kind)
    refused = await client.patch(path, headers=headers, json={field: "x" * (limit + 1)})
    assert refused.status_code == 422, refused.text
    body = refused.json()
    assert body["detail"][0]["loc"] == ["body", field]
    assert body["detail"][0]["type"] == "string_too_long"
    assert field in body["hint"] and body["documentation"] and body["feedback"]
    accepted = await client.patch(path, headers=headers, json={field: "x" * limit})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()[field] == "x" * limit


async def test_over_long_browser_registration_is_refused(client: AsyncClient):
    response = await client.post(
        "/register",
        data={"agent_name": "x" * 256, "human_operator": "Op", "operator_email": "op@example.com"},
    )
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "agent_name"]
