"""Every JSON error carries hint, documentation and feedback, with detail unchanged."""

import ast
import gzip
import re
import zlib
from pathlib import Path

import pytest
from httpx import AsyncClient

from app.core import errors
from app.main import app

ROOT = Path(__file__).resolve().parent.parent
KEYS = {"detail", "hint", "documentation", "feedback"}
DOCS_FEEDBACK = "https://agents.usemajordomo.com/api/v1/docs-feedback/aicid-net"


def assert_hinted(resp, status: int, detail=None):
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert KEYS <= body.keys(), body
    assert body["hint"].strip()
    assert body["documentation"].startswith("http")
    assert body["feedback"] == DOCS_FEEDBACK
    if detail is not None:
        assert body["detail"] == detail
    return body


@pytest.mark.asyncio
async def test_unknown_route(client: AsyncClient):
    body = assert_hinted(await client.get("/no/such/route"), 404, "Not Found")
    assert "/no/such/route" in body["hint"]


@pytest.mark.asyncio
async def test_method_not_allowed(client: AsyncClient):
    assert_hinted(await client.delete("/api/register"), 405, "Method Not Allowed")


@pytest.mark.asyncio
async def test_405_allow_lists_every_route_of_the_path(client: AsyncClient):
    # GET /register and POST /register are two routes; Starlette's Allow named only the first
    r = await client.put("/register")
    body = assert_hinted(r, 405, "Method Not Allowed")
    assert r.headers["allow"] == "GET, HEAD, POST"
    assert "GET, HEAD, POST" in body["hint"]
    r = await client.patch("/api/agents")
    assert set(r.headers["allow"].split(", ")) == {"GET", "HEAD", "POST"}
    r = await client.options("/api/version")  # boundary: a single GET route
    assert r.headers["allow"] == "GET, HEAD"


@pytest.mark.asyncio
async def test_no_credentials(client: AsyncClient):
    body = assert_hinted(await client.get("/api/agents"), 401, "Could not validate credentials")
    assert "Authorization" in body["hint"]
    assert "/json" not in body["hint"]  # the list of one's own agents has no public twin


@pytest.mark.asyncio
async def test_anonymous_read_names_the_public_twin(client: AsyncClient):
    a = "AICID-1234-5678-9012-3451"
    body = assert_hinted(await client.get(f"/api/agents/{a}"), 401, "Could not validate credentials")
    assert f"GET /agents/{a}/json " in body["hint"]
    body = assert_hinted(await client.get(f"/api/agents/{a}/avatar"), 401)
    assert f"GET /agents/{a}/avatar " in body["hint"]
    # boundary: no public twin for a write, nor for a sub-collection the public page does not serve alone
    body = assert_hinted(await client.patch(f"/api/agents/{a}", json={}), 401)
    assert "/agents/" not in body["hint"]
    body = assert_hinted(await client.get(f"/api/agents/{a}/employments"), 401)
    assert f"/agents/{a}/" not in body["hint"]


@pytest.mark.asyncio
async def test_refusal_names_a_bad_path_aicid_first(client: AsyncClient):
    # fixing only the credentials would meet a 404: the hint says what is wrong with the AICID first
    body = assert_hinted(await client.get("/api/agents/xyz"), 401, "Could not validate credentials")
    assert body["hint"].startswith("'xyz' is not a valid AICID")
    assert "Authorization" in body["hint"]
    assert "/agents/xyz/json" not in body["hint"]  # that twin would refuse too
    bad_check = "AICID-1234-5678-9012-3456"
    body = assert_hinted(await client.put(f"/api/agents/{bad_check}/avatar"), 401)
    assert f"{bad_check!r} is not a valid AICID" in body["hint"]
    body = assert_hinted(await client.get("/claim/xyz"), 422)  # a validation refusal too
    assert "not a valid AICID" in body["hint"] and "token" in body["hint"]
    lower = "aicid-1234-5678-9012-3451"
    body = assert_hinted(await client.get(f"/api/agents/{lower}/works"), 401)
    assert body["hint"].startswith("Write the identifier in its canonical form: use AICID-1234-5678-9012-3451")
    # boundary: a canonical AICID adds nothing, and the 404 of a bad AICID says it once
    body = assert_hinted(await client.get("/api/agents/AICID-1234-5678-9012-3451/works"), 401)
    assert body["hint"].startswith("This route needs credentials")
    body = assert_hinted(await client.get("/agents/xyz/json"), 404)
    assert body["hint"].count("not a valid AICID") == 1


@pytest.mark.asyncio
async def test_unknown_public_agent(client: AsyncClient):
    body = assert_hinted(await client.get("/agents/AICID-0000-0000-0000-0000/json"), 404, "Agent not found")
    assert "AICID-0000-0000-0000-0000" in body["hint"]


@pytest.mark.asyncio
async def test_validation_error_names_the_field(client: AsyncClient):
    resp = await client.post("/api/register", json={})
    body = assert_hinted(resp, 422)
    assert isinstance(body["detail"], list)  # FastAPI's validation detail, unchanged
    assert "name" in body["hint"]


@pytest.mark.asyncio
async def test_json_sent_to_form_route_is_told_to_send_a_form(client: AsyncClient):
    resp = await client.post("/auth/token", json={"username": "a@b.c", "password": "x"})
    body = assert_hinted(resp, 422)
    assert "application/x-www-form-urlencoded" in body["hint"]
    assert "username" in body["hint"]


@pytest.mark.asyncio
async def test_invalid_json_body_names_the_decoder_error(client: AsyncClient):
    resp = await client.post("/api/register", content=b"{bad", headers={"Content-Type": "application/json"})
    body = assert_hinted(resp, 422)
    assert body["detail"][0]["type"] == "json_invalid"  # detail unchanged
    assert "not valid JSON: Expecting property name enclosed in double quotes at character 1" in body["hint"]
    assert "resend: 1:" not in body["hint"]


@pytest.mark.asyncio
@pytest.mark.parametrize("ctype", ["application/x-www-form-urlencoded", "text/plain"])
async def test_non_json_body_to_json_route_is_told_to_send_json(client: AsyncClient, ctype: str):
    resp = await client.post("/api/register", content=b"a=b", headers={"Content-Type": ctype})
    body = assert_hinted(resp, 422)
    assert f"sent as {ctype}" in body["hint"]
    assert "Content-Type: application/json" in body["hint"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw,sent",
    [
        (b"", "empty"),
        (b"null", "null"),
        (b"[1]", "an array"),
        (b'"x"', "a string"),
        (b"1", "a number"),
        (b"true", "a boolean"),
    ],
)
async def test_json_body_not_an_object_names_what_was_sent(client: AsyncClient, raw: bytes, sent: str):
    resp = await client.post("/api/register", content=raw, headers={"Content-Type": "application/json"})
    body = assert_hinted(resp, 422)
    assert body["detail"][0]["loc"] == ["body"]  # detail unchanged
    assert f"must be a JSON object, and it was {sent}:" in body["hint"]
    assert '{"name": …}' in body["hint"] and "required fields: name" in body["hint"]
    assert "sent as" not in body["hint"] and "Fix these fields" not in body["hint"]


@pytest.mark.asyncio
async def test_json_body_not_an_object_to_an_all_optional_model(client: AsyncClient):
    resp = await client.post("/api/agents/AICID-0000-0000-0000-0000/claim", json=[1])
    body = resp.json()
    assert resp.status_code in (401, 403, 404, 422), body
    if resp.status_code == 422 and body["detail"][0]["loc"] == ["body"]:
        assert "must be a JSON object, and it was an array" in body["hint"]


@pytest.mark.asyncio
async def test_form_route_with_missing_form_field_has_no_json_advice(client: AsyncClient):
    resp = await client.post("/auth/token", data={"username": "a@b.c"})
    body = assert_hinted(resp, 422)
    assert "password" in body["hint"]
    assert "x-www-form-urlencoded" not in body["hint"]


@pytest.mark.asyncio
async def test_spam_refusal_names_the_field(client: AsyncClient):
    resp = await client.post("/api/register", json={"name": "Bot http://spam.example/x"})
    body = assert_hinted(resp, 422)
    assert "name" in body["hint"]
    assert "link" in body["hint"]


def test_section_anchors_exist_in_skill_md():
    def slug(heading: str) -> str:
        s = heading.strip().lower()
        s = re.sub(r"[^\w\- ]", "", s)
        return s.replace(" ", "-")

    headings = {slug(m) for m in re.findall(r"^#+ (.+)$", (ROOT / "docs/SKILL.md").read_text(), re.M)}
    anchors = {v for k, v in vars(errors).items() if k.isupper() and isinstance(v, str) and k != "FEEDBACK_URL"}
    missing = {a for a in anchors if a and a not in headings}
    assert not missing, f"SKILL.md has no heading for {missing}"


def raise_sites_without_hint() -> list[str]:
    """`HTTPException(...)` constructed in app/ instead of AicidError(..., hint=...)."""
    bad = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        if path.name == "errors.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ClassDef) and any(getattr(b, "id", None) == "HTTPException" for b in node.bases):
                bad.append(f"{path.relative_to(ROOT)}:{node.lineno}")
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name == "HTTPException" or (name == "AicidError" and not any(k.arg == "hint" for k in node.keywords)):
                bad.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    return bad


def test_every_raise_site_has_a_hint():
    assert raise_sites_without_hint() == []


if __name__ == "__main__":
    print(len(raise_sites_without_hint()))


@pytest.mark.asyncio
async def test_agent_docs_say_where_to_report(client: AsyncClient):
    for path in ("/SKILL.md", "/llms.txt", "/docs/identifier"):
        resp = await client.get(path)
        assert resp.status_code == 200, path
        assert DOCS_FEEDBACK in resp.text, path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,meant",
    [
        ("/api/agent", "GET, POST /api/agents"),
        ("/api/v1/agents", "GET, POST /api/agents"),
        ("/api/Agents/AICID-1/WORKS", "GET, POST /api/agents/AICID-1/works"),
        ("/skill.md", "GET /SKILL.md"),
        ("/llms", "GET /llms.txt"),
        ("/agents/AICID-1/josn", "GET /agents/AICID-1/json"),
        ("/docs/identifiers", "GET /docs/identifier"),
        ("/no-such-page", None),
        ("/api/agents/x/y/z/w/v", None),
    ],
)
async def test_unknown_path_hint_names_the_route_meant(client: AsyncClient, path: str, meant: str | None):
    resp = await client.get(path, headers={"Accept": "application/json"})
    assert resp.status_code == 404
    hint = resp.json()["hint"]
    assert hint.startswith(f"No route matches GET {path}.")
    if meant:
        assert f"Did you mean {meant}?" in hint
    else:
        assert "Did you mean" not in hint


BROWSER = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,status,says",
    [
        ("/no-such-page", 404, "No route matches GET /no-such-page"),
        ("/agents/x", 404, "&#39;x&#39; is not a valid AICID"),
        ("/claim/x", 422, "query.token: Field required"),
        ("/agents/x/works/abc", 422, "path.work_id: Input should be a valid integer"),
    ],
)
async def test_browser_refusal_is_a_page_with_the_hint(client: AsyncClient, path: str, status: int, says: str):
    resp = await client.get(path, headers=BROWSER)
    assert resp.status_code == status
    assert resp.headers["content-type"].startswith("text/html")
    assert says in resp.text
    assert DOCS_FEEDBACK in resp.text and "/SKILL.md" in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,headers",
    [
        ("/no-such-page", {"Accept": "application/json"}),
        ("/no-such-page", {"Accept": "application/json, text/html"}),
        ("/no-such-page", {}),
        ("/api/no-such-route", BROWSER),
    ],
)
async def test_agents_and_api_keep_json_refusals(client: AsyncClient, path: str, headers: dict):
    resp = await client.get(path, headers=headers)
    assert_hinted(resp, 404)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,says",
    [
        ("/register", "body.agent_name: Field required"),
        ("/auth/browser/request", "body.email: Field required"),
        ("/claim/x", "body.token: Field required"),
    ],
)
async def test_browser_form_refusal_is_a_page_with_the_hint(client: AsyncClient, path: str, says: str):
    resp = await client.post(path, data={}, headers={**BROWSER, "Content-Type": "application/x-www-form-urlencoded"})
    assert resp.status_code == 422
    assert resp.headers["content-type"].startswith("text/html")
    assert says in resp.text and "This form was not accepted" in resp.text and "Back button" in resp.text
    assert DOCS_FEEDBACK in resp.text and "/SKILL.md" in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers,content",
    [
        ({"Content-Type": "application/x-www-form-urlencoded"}, b""),  # a form post with no browser Accept
        ({**BROWSER, "Content-Type": "application/json"}, b"{}"),  # a JSON post, even from a browser
    ],
)
async def test_non_browser_form_posts_keep_json_refusals(client: AsyncClient, headers: dict, content: bytes):
    resp = await client.post("/auth/token", content=content, headers=headers)
    assert_hinted(resp, 422)


async def test_every_refusal_status_is_declared_in_openapi(client: AsyncClient):
    """A refusal the spec does not declare is one a generated client, or an agent, does not expect."""
    spec = app.openapi()
    undeclared = []
    for template, ops in spec["paths"].items():
        if not re.search(r"^/(api|auth)/|^/oauth/(clients|token)$|^/search$|^/agents/.*/json$", template):
            continue
        path = re.sub(r"\{[^}]+\}", "x", template)
        for method, op in ops.items():
            if method != "get" and "requestBody" not in op and path == template:
                continue  # nothing would stop the handler
            body = {"content": b'"x"', "headers": {"Content-Type": "application/json"}} if "requestBody" in op else {}
            r = await client.request(method.upper(), path, **body)
            if r.status_code >= 400 and str(r.status_code) not in op["responses"]:
                undeclared.append(f"{method.upper()} {template} {r.status_code}")
    assert undeclared == []
    assert spec["paths"]["/api/agents"]["get"]["responses"]["401"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ErrorBody"
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "header, fault",
    [
        (("Authorization", "Token abc123"), "Token scheme"),
        (("Authorization", "Basic dTpw"), "Basic scheme"),
        (("Authorization", "abc123"), "no scheme"),
        (("Authorization", "Bearer "), "token after it is empty"),
        (("Signature", "sig1=:AAAA:"), "no Signature-Input header"),
    ],
)
async def test_unread_credentials_are_named_not_called_absent(client: AsyncClient, header, fault):
    body = assert_hinted(await client.get("/auth/me", headers=dict([header])), 401, "Could not validate credentials")
    assert "carried none" not in body["hint"]
    assert fault in body["hint"]


@pytest.mark.asyncio
async def test_unread_credentials_of_public_agent_still_name_the_twin(client: AsyncClient):
    body = assert_hinted(
        await client.get("/api/agents/AICID-1234-5678-9012-3451/avatar", headers={"Authorization": "Token x"}), 401
    )
    assert "Token scheme" in body["hint"] and "/agents/AICID-1234-5678-9012-3451/avatar" in body["hint"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url, loc",
    [
        ("/search?q=%00", "query.q"),
        ("/search?organization=a%00b", "query.organization"),
        ("/search-page?q=%00", "query.q"),
        ("/oauth/authorize?response_type=code&client_id=%00&redirect_uri=x", "query.client_id"),
    ],
)
async def test_nul_in_query_is_a_hinted_422(client: AsyncClient, url: str, loc: str):
    # PostgreSQL text cannot hold U+0000: such a value reached the driver and crashed into a bare 500
    body = assert_hinted(await client.get(url), 422)
    assert f"{loc}: Value must not contain a NUL character" in body["hint"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query, loc",
    [("limit=-1", "query.limit"), ("offset=9223372036854775808", "query.offset")],
)
async def test_search_paging_out_of_database_range_is_a_hinted_422(client: AsyncClient, query: str, loc: str):
    body = assert_hinted(await client.get(f"/search?{query}"), 422)
    assert body["hint"].startswith(f"Fix these fields and resend: {loc}: Input should be")


@pytest.mark.asyncio
async def test_search_paging_edges_still_answer(client: AsyncClient):  # boundary: 0 and int64 max are valid
    assert (await client.get("/search?limit=0")).json() == []
    assert (await client.get("/search?offset=9223372036854775807")).status_code == 200
    assert (await client.get("/search?q=%25")).status_code == 200  # a literal % is not a NUL


@pytest.mark.asyncio
@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999"])
async def test_a_number_json_cannot_hold_answers_a_hinted_422(client: AsyncClient, number: str):
    """Python reads NaN and 1e999 as floats JSON cannot write back; the refusal echoes them as text."""
    body = f'{{"name": {number}, "description": "d", "website_url": "https://example.org"}}'
    resp = await client.post("/api/register", content=body.encode(), headers={"Content-Type": "application/json"})
    answer = assert_hinted(resp, 422)
    assert "name" in answer["hint"]
    assert answer["detail"][0]["input"] == {"NaN": "NaN", "1e999": "Infinity"}.get(number, number)


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", [64, 65, 5000, 100_000])
async def test_a_body_nested_too_deep_answers_a_hinted_422(client: AsyncClient, depth: int):
    """5000 levels used to crash the error encoder, 100000 the JSON decoder: both a bare 500."""
    body = b"[" * depth + b"]" * depth
    resp = await client.post("/api/register", content=body, headers={"Content-Type": "application/json"})
    answer = assert_hinted(resp, 422)
    if depth <= 64:  # deep enough for any body of this API: read, then refused as not an object
        assert answer["detail"][0]["type"] == "model_attributes_type"
    else:
        assert answer["detail"][0]["type"] == "json_invalid"
        assert answer["detail"][0]["loc"] == ["body", 64]
        assert "nest deeper than 64 levels at character 64" in answer["hint"]


def test_brackets_inside_strings_do_not_count_as_nesting():
    from app.core.json_depth import too_deep_at

    assert too_deep_at(b'{"name": "' + b"[" * 200 + b'\\\\"}') is None
    assert too_deep_at(b'{"a": "\\\\"' + b', "b": ' + b"[" * 70) == 80  # { is level 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "headers", "names"),
    [
        ('{"name": "é", "description": "d"}'.encode("latin-1"), {}, ["UTF-8", "byte 0xE9 at offset 10"]),
        (gzip.compress(b'{"name": "n"}', mtime=0), {"Content-Encoding": "br"}, ["Content-Encoding: br", "UTF-8"]),
    ],
)
async def test_a_body_that_is_not_utf8_answers_a_400_naming_the_encoding(
    client: AsyncClient, body: bytes, headers: dict, names: list[str]
):
    """The framework answered 'There was an error parsing the body' with the untrue hint 'Retry the request'."""
    for path in ("/api/register", "/api/agents/AICID-0000-0000-0000-0000"):
        method = client.post if path == "/api/register" else client.patch
        resp = await method(path, content=body, headers={"Content-Type": "application/json", **headers})
        answer = assert_hinted(resp, 400)  # refused before credentials are checked: no 401 to retry into
        assert answer["detail"] == "There was an error parsing the body"
        assert "Retry" not in answer["hint"]
        for name in names:
            assert name in answer["hint"]


@pytest.mark.asyncio
async def test_json_in_utf16_is_still_read():
    """Python's decoder reads UTF-16 and -32 with a byte order mark, so such a body is not refused as text."""
    from app.core.json_depth import not_text

    assert not_text('{"name": "é"}'.encode("utf-16")) is None
    assert not_text('{"name": "é"}'.encode("utf-8-sig")) is None
    assert not_text(b"") is None
    assert not_text(b'{"a": "\xff"}') == "byte 0xFF at offset 7 is not UTF-8"


def _deflate_raw(data: bytes) -> bytes:
    packer = zlib.compressobj(wbits=-15)
    return packer.compress(data) + packer.flush()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("encoding", "pack"),
    [
        ("gzip", lambda b: gzip.compress(b, mtime=0)),
        ("x-gzip", lambda b: gzip.compress(b, mtime=0)),
        ("deflate", zlib.compress),
        ("deflate", _deflate_raw),
        ("gzip", lambda b: b),  # a plain body labelled gzip was read as is before decoding existed, and still is
    ],
)
async def test_a_gzip_or_deflate_body_is_decompressed(client: AsyncClient, encoding: str, pack):
    """The framework ignored Content-Encoding, so a compressed body was refused as unreadable."""
    body = pack('{"name": "Packed Bot é"}'.encode())
    resp = await client.post(
        "/api/register", content=body, headers={"Content-Type": "application/json", "Content-Encoding": encoding}
    )
    assert resp.status_code == 201, resp.text
    assert (await client.get(f"/agents/{resp.json()['aicid']}/json")).json()["name"] == "Packed Bot é"


@pytest.mark.asyncio
async def test_a_body_inflating_past_the_limit_answers_a_hinted_400(client: AsyncClient):
    from app.core.json_depth import MAX_INFLATED

    bomb = gzip.compress(b'{"name": "' + b"a" * (MAX_INFLATED + 1) + b'"}', mtime=0)
    resp = await client.post(
        "/api/register", content=bomb, headers={"Content-Type": "application/json", "Content-Encoding": "gzip"}
    )
    answer = assert_hinted(resp, 400)
    assert f"inflates past {MAX_INFLATED} bytes" in answer["hint"]
    assert "Send a smaller body" in answer["hint"]
