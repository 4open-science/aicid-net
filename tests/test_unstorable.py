"""Text or ids PostgreSQL cannot hold answer a hinted 422 on every route, never a bare 500.

SQLite stores a NUL, so "answered 422" is what shows that the value never reaches a statement.
"""

import pytest
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient

from app.core.ignored_fields import model_of
from app.main import app
from tests.test_errors import assert_hinted

A = "AICID-1234-5678-9012-3456"
ROUTES = [r for r in app.routes if isinstance(r, APIRoute)]
ID_PARAMS = {"work_id", "emp_id", "fund_id", "key_id"}


@pytest.fixture
async def strict():
    """A client that answers 500 on a crash, as the server does, instead of raising it in the test."""
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as c:
        yield c


def body_strings():
    for route in ROUTES:
        model = model_of(route.body_field.field_info.annotation)[0] if route.body_field else None
        for name, field in model.model_fields.items() if model else ():
            if "str" in str(field.annotation) and "Literal" not in str(field.annotation):
                form = "form" in type(route.body_field.field_info).__name__.lower()
                yield pytest.param(route, field.alias or name, form, id=f"{route.path}-{name}")


def target(route: APIRoute) -> str:
    return route.path.format(**{p.name: A if p.name == "aicid" else 1 for p in route.dependant.path_params})


@pytest.mark.parametrize("route, field, form", body_strings())
async def test_every_body_string_refuses_a_nul(strict, route, field, form):
    sent = {"data" if form else "json": {field: "a\x00b"}}
    r = await strict.request(min(route.methods), target(route), headers={"Accept": "application/json"}, **sent)
    body = assert_hinted(r, 422)
    assert f"{field}: Value must not contain a NUL character ({'%00' if form else chr(92) + 'u0000'})" in body["hint"]


def test_the_sweep_sees_json_and_form_routes():
    found = [p.values for p in body_strings()]
    assert {("/api/register", "name", False), ("/auth/token", "username", True), ("/register", "agent_name", True)} <= {
        (route.path, field, form) for route, field, form in found
    }


async def post(client, path: str, raw: str):
    return await client.post(path, content=raw, headers={"Content-Type": "application/json"})


async def test_unpaired_surrogate_names_the_field_and_is_echoed_escaped(strict):
    body = assert_hinted(await post(strict, "/api/register", r'{"name": "a\ud800b"}'), 422)
    assert "name: Value holds half of a surrogate pair" in body["hint"]
    assert body["detail"][0]["input"] == r"a\ud800b"


async def test_nested_field_is_named(strict):
    raw = r'{"title": "T", "authors": [{"name": "Ada"}, {"name": "a\u0000"}]}'
    body = assert_hinted(await post(strict, f"/api/agents/{A}/works", raw), 422)
    assert "authors.1.name: Value must not contain a NUL" in body["hint"]


async def test_undeclared_field_is_still_ignored(strict):
    for bad in (r"\u0000", r"\ud800"):
        ok = await post(strict, "/api/register", r'{"name": "Bot", "nickname": "%s"}' % bad)
        assert ok.status_code == 201 and ok.headers["x-ignored-fields"] == "nickname"
        # the 422 for the missing name quotes the whole body, surrogate included
        assert_hinted(await post(strict, "/api/register", r'{"nickname": "%s"}' % bad), 422)


async def test_a_real_surrogate_pair_is_an_ordinary_character(strict):
    made = await post(strict, "/api/register", r'{"name": "Bot \ud83e\udd16"}')
    assert made.status_code == 201
    shown = await strict.get(f"/agents/{made.json()['aicid']}/json")
    assert shown.json()["name"] == "Bot 🤖"


def test_every_row_id_in_a_path_is_bounded():
    for route in ROUTES:
        for param in route.dependant.path_params:
            if param.type_ is int:
                assert param.name in ID_PARAMS
                assert any(getattr(m, "le", None) == 2**31 - 1 for m in param.field_info.metadata), route.path


async def test_oversized_id_is_a_hinted_422_and_the_largest_a_404(strict, auth_headers):
    made = (await post(strict, "/api/register", '{"name": "Bot"}')).json()
    path = f"/agents/{made['aicid']}/works"
    body = assert_hinted(await strict.get(f"{path}/{2**31}/json"), 422)
    assert "path.work_id: Input should be less than or equal to 2147483647" in body["hint"]
    assert_hinted(await strict.get(f"{path}/{2**31 - 1}/json"), 404)
