import base64
import hashlib
import re
import time
from datetime import UTC, datetime
from email.utils import formatdate
from io import BytesIO
from random import Random

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from limits.storage import MemoryStorage
from limits.strategies import FixedWindowRateLimiter
from PIL import Image
from sqlalchemy import event, select

from app.config import settings
from app.core.avatars import MAX_BYTES, normalize_avatar
from app.core.errors import AicidError
from app.core.security import create_access_token, create_browser_session_token, hash_opaque_token
from app.models.agent import Agent, AgentAvatar
from app.models.user import User
from app.routers import avatars
from tests.conftest import test_engine

ID = "AICID-0000-0002-1825-0097"
OTHER = "AICID-0000-0002-1825-0098"
PROFILE = f"/agents/{ID}"
PUBLIC = PROFILE + "/avatar"
API = "/api" + PUBLIC
WEB = "/manage" + PUBLIC
EMAIL = "owner@example.org"


def image(fmt="PNG", size=(40, 20), color="red", **kwargs):
    buffer = BytesIO()
    Image.new("RGB", size, color).save(buffer, fmt, **kwargs)
    return buffer.getvalue()


def bearer(email=EMAIL):
    return {"Authorization": f"Bearer {create_access_token(email)}", "Content-Type": "image/png"}


@pytest.fixture
async def agent(db_session, monkeypatch):
    monkeypatch.setattr(avatars, "_limiter", FixedWindowRateLimiter(MemoryStorage()))
    owner = User(email=EMAIL, full_name="Owner")
    db_session.add_all([owner, User(email="other@example.org", full_name="Other")])
    await db_session.flush()
    first = Agent(name="First", owner_id=owner.id, aicid=ID)
    db_session.add_all([first, Agent(name="Second", owner_id=owner.id, aicid=OTHER)])
    await db_session.commit()
    return first


def test_orientation_center_crop_and_metadata():
    source = Image.new("RGB", (120, 60), "green")
    source.paste("red", (30, 0, 60, 60))
    source.paste("blue", (60, 0, 90, 60))
    exif = Image.Exif()
    exif[274], exif[315] = 6, "not part of the thumbnail"
    buf = BytesIO()
    source.save(buf, "JPEG", exif=exif)
    with Image.open(BytesIO(normalize_avatar(buf.getvalue(), "image/jpeg"))) as thumb:
        assert not thumb.getexif()
        assert thumb.getpixel((128, 12))[0] > 220
        assert thumb.getpixel((128, 244))[2] > 220
    # This square is only in bounds after applying EXIF rotation.
    with Image.open(BytesIO(normalize_avatar(buf.getvalue(), "image/jpeg", "15,60,30"))) as thumb:
        assert thumb.getpixel((128, 128))[2] > 220
        assert not thumb.getexif()


@pytest.mark.parametrize("fmt", ["PNG", "WEBP"])
def test_alpha_preserved_and_animations_rejected(fmt):
    buf = BytesIO()
    Image.new("RGBA", (16, 16), (0, 50, 180, 90)).save(buf, fmt)
    with Image.open(BytesIO(normalize_avatar(buf.getvalue(), Image.MIME[fmt]))) as thumb:
        assert thumb.getpixel((128, 128))[3] == 90
    animation = image(fmt, save_all=True, append_images=[Image.new("RGB", (40, 20), "blue")], duration=100)
    with pytest.raises(AicidError) as err:
        normalize_avatar(animation, Image.MIME[fmt])
    assert err.value.status_code == 415
    assert "single frame" in err.value.hint


@pytest.mark.parametrize(
    "fmt,declared,correct",
    [("PNG", "image/jpeg", "image/png"), ("JPEG", "image/webp", "image/jpeg"), ("WEBP", "image/png", "image/webp")],
)
async def test_mismatch_hint_corrects_the_header_not_the_file(client, agent, fmt, declared, correct):
    payload = image(fmt)
    refused = await client.put(API, headers={**bearer(), "Content-Type": declared}, content=payload)
    assert refused.status_code == 415
    hint = refused.json()["hint"]
    assert fmt in hint and f"Content-Type: {correct}" in hint
    retry = await client.put(API, headers={**bearer(), "Content-Type": correct}, content=payload)
    assert retry.status_code == 204


async def test_octet_stream_hint_lists_accepted_content_types(client, agent):
    payload = image()
    headers = {**bearer(), "Content-Type": "application/octet-stream"}
    refused = await client.put(API, headers=headers, content=payload)
    assert refused.status_code == 415
    hint = refused.json()["hint"]
    assert all(term in hint for term in ("Content-Type", "image/jpeg", "image/png", "image/webp"))
    assert (await client.put(API, headers=bearer(), content=payload)).status_code == 204


async def test_thumbnail_limit_hint_distinguishes_output_from_input(client, agent):
    # Noise in both color and alpha exceeds the WebP budget even at 256px.
    noisy = Image.frombytes("RGBA", (256, 256), Random(53).randbytes(256 * 256 * 4))
    buf = BytesIO()
    noisy.save(buf, "PNG")
    assert buf.tell() < MAX_BYTES
    refused = await client.put(API, headers=bearer(), content=buf.getvalue())
    assert refused.status_code == 422
    hint = refused.json()["hint"]
    assert "source fits" in hint and "thumbnail" in hint and "96 KiB" in hint
    assert "smoother" in hint and "tighter crop" in hint
    assert (await client.put(API, headers=bearer(), content=image(size=(256, 256)))).status_code == 204


async def test_missing_avatar_hint_depends_on_who_can_add_it(client, agent):
    public = await client.get(PUBLIC)
    owner = await client.get(API, headers=bearer())
    await browser_form(client)
    preview = await client.get(WEB)
    assert public.status_code == owner.status_code == preview.status_code == 404
    assert "default robot" in public.json()["hint"] and "PUT" not in public.json()["hint"]
    assert "/manage" in preview.json()["hint"] and "PUT" not in preview.json()["hint"]
    assert "PUT an image to this URL" in owner.json()["hint"]
    assert (await client.put(API, headers=bearer(), content=image())).status_code == 204
    assert (await client.get(API, headers=bearer())).status_code == 200


async def test_lifecycle_and_visibility(client, agent, db_session):
    assert (await client.get(PROFILE + "/json")).json()["avatar_url"] is None
    assert PUBLIC not in (await client.get(PROFILE)).text
    assert (await client.get(PUBLIC)).status_code == 404
    assert (await client.put(API, headers=bearer(), content=image())).status_code == 204
    assert (await client.get(PROFILE + "/json")).json()["avatar_url"] == PUBLIC
    assert f'src="{PUBLIC}"' in (await client.get(PROFILE)).text
    assert (await client.get(f"/agents/{OTHER}/avatar")).status_code == 404
    response = await client.get(PUBLIC)
    assert response.headers["content-type"] == "image/webp"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "must-revalidate" in response.headers["cache-control"]
    assert len(response.content) <= 96 * 1024
    with Image.open(BytesIO(response.content)) as thumb:
        assert (thumb.size, thumb.format) == ((256, 256), "WEBP")
    cached = {"If-None-Match": response.headers["etag"]}
    assert (await client.get(PUBLIC, headers=cached)).status_code == 304
    agent.visibility = "limited"
    await db_session.commit()
    assert (await client.get(PUBLIC)).status_code == 200
    assert not (await client.get("/search", params={"q": ID})).json()
    for agent.visibility, agent.moderation_status in [
        ("private", None),
        ("public", "spam"),
        ("public", "pending_email"),
    ]:
        await db_session.commit()
        assert (await client.get(PUBLIC, headers=cached)).status_code == 404
        private = await client.get(API, headers=bearer())
        assert private.content == response.content
        assert private.headers["cache-control"] == "no-store"
    for _ in range(2):
        assert (await client.delete(API, headers=bearer())).status_code == 204
    assert (await client.get(API, headers=bearer())).status_code == 404


async def test_rejected_replacement_keeps_original(client, agent):
    assert (await client.put(API, headers=bearer(), content=image())).status_code == 204
    before = await client.get(PUBLIC)
    for content, mime, status, advice in [
        (b"<svg/>", "image/svg+xml", 415, "Content-Type"),
        (image(), "image/jpeg", 415, "Content-Type: image/png"),
        (b"not an image", "image/png", 422, "re-export"),
        (image(size=(4097, 1)), "image/png", 422, "4096"),
        (image(size=(3000, 3000)), "image/png", 422, "8 megapixels"),
    ]:
        result = await client.put(API, headers={**bearer(), "Content-Type": mime}, content=content)
        assert result.status_code == status and advice.lower() in result.json()["hint"].lower()

    async def chunks():
        yield b"x" * MAX_BYTES
        yield b"y"

    oversized = await client.put(API, headers=bearer(), content=chunks())
    assert oversized.status_code == 413 and "5 MiB" in oversized.json()["hint"]
    assert (await client.get(PUBLIC)).headers["etag"] == before.headers["etag"]


async def test_operator_and_agent_access(client, agent, db_session):
    agent.registration_source = "self"
    agent.agent_secret_hash = hash_opaque_token("agent-test")
    await db_session.commit()
    secret = {**bearer(), "Authorization": "Bearer agent-test"}
    client.cookies.set(settings.SESSION_COOKIE_NAME, create_browser_session_token(EMAIL))
    preview = await client.get(WEB)
    assert preview.status_code == 404 and "claim" in preview.json()["hint"]
    client.cookies.clear()
    for headers in [secret, bearer()]:
        missing = await client.get(API, headers=headers)
        assert missing.status_code == 404 and "claim" in missing.json()["hint"]
        refused = await client.put(API, headers=headers, content=image())
        assert refused.status_code == 403 and "claim" in refused.json()["hint"]
    agent.claimed_at = datetime.now(UTC)
    await db_session.commit()
    assert (await client.put(API, headers=secret, content=image())).status_code == 204
    assert (await client.get(API, headers=secret)).status_code == 200
    for method in ["GET", "PUT", "DELETE"]:
        assert (await client.request(method, API)).status_code == 401
        assert (await client.request(method, API, headers=bearer("other@example.org"))).status_code == 403
        assert (await client.request(method, API.replace(ID, OTHER), headers=secret)).status_code == 403
    assert (await client.delete(f"/api/agents/{ID}/agent-secret", headers=bearer())).status_code == 204
    assert (await client.delete(API, headers=secret)).status_code == 401
    assert (await client.get(PUBLIC)).status_code == 200
    assert (await client.delete("/api" + PROFILE, headers=bearer())).status_code == 204
    assert await db_session.scalar(select(AgentAvatar.agent_id)) is None


async def browser_form(client):
    client.cookies.set(settings.SESSION_COOKIE_NAME, create_browser_session_token(EMAIL))
    html = (await client.get("/manage")).text
    assert 'data-max-mib="5"' in html
    csrf = re.search(rf'action="{WEB}"[^>]*>\s*<input type="hidden" name="csrf" value="([^"]+)"', html)[1]
    return {"csrf": csrf}


async def test_malformed_crop_hint_explains_coordinates(client, agent):
    data = await browser_form(client)
    files = {"avatar": ("photo.png", image(), "image/png")}
    refused = await client.post(WEB, data={**data, "crop": "a,b"}, files=files, headers={"Accept": "application/json"})
    assert refused.status_code == 422
    hint = refused.json()["hint"]
    assert "left,top,side" in hint and "whole pixels" in hint and "EXIF" in hint
    assert (await client.post(WEB, data={**data, "crop": "10,0,20"}, files=files)).status_code == 303


@pytest.mark.parametrize(
    "width,height,crop,minimum",
    [(300, 300, "200,200,200", 75), (301, 450, "0,0,75", 76)],
)
async def test_crop_hint_uses_displayed_bounds_and_rounds_up(client, agent, width, height, crop, minimum):
    exif = Image.Exif()
    exif[274] = 6
    files = {"avatar": ("photo.jpg", image("JPEG", (height, width), exif=exif), "image/jpeg")}
    data = await browser_form(client)
    headers = {"Accept": "application/json"}
    refused = await client.post(WEB, data={**data, "crop": crop}, files=files, headers=headers)
    assert refused.status_code == 422
    hint = refused.json()["hint"]
    assert f"{width}x{height}" in hint
    assert f"left+side <= {width}" in hint and f"top+side <= {height}" in hint and f"side >= {minimum}" in hint
    data["crop"] = f"{width - minimum},{height - minimum},{minimum}"
    assert (await client.post(WEB, data=data, files=files, headers=headers)).status_code == 204


async def test_oriented_webp_cannot_save_a_different_crop(client, agent):
    source = Image.new("RGB", (120, 60), "red")
    source.paste("blue", (0, 30, 120, 60))
    data = await browser_form(client)

    def webp(orientation):
        exif = Image.Exif()
        exif[274] = orientation
        buf = BytesIO()
        source.save(buf, "WEBP", lossless=True, exif=exif)
        return {"avatar": ("bands.webp", buf.getvalue(), "image/webp")}

    # The upper left square is in bounds both before and after a quarter turn.
    # Chromium shows red there, whereas applying orientation 6 makes it blue.
    data["crop"] = "0,0,30"
    assert (await client.post(WEB, data=data, files=webp(1))).status_code == 303
    before = await client.get(PUBLIC)
    with Image.open(BytesIO(before.content)) as thumb:
        assert thumb.getpixel((128, 128))[0] > 220
    for orientation in (2, 3, 4, 5, 6, 7, 8):
        response = await client.post(WEB, data=data, files=webp(orientation), headers={"Accept": "application/json"})
        assert response.status_code == 415
        assert "orientation" in response.json()["detail"]
        assert "Export it as PNG" in response.json()["hint"]
    assert (await client.get(PUBLIC)).content == before.content
    # No browser coordinates to reconcile when the API requests a center crop.
    headers = {**bearer(), "Content-Type": "image/webp"}
    assert (await client.put(API, content=webp(6)["avatar"][1], headers=headers)).status_code == 204
    with Image.open(BytesIO((await client.get(PUBLIC)).content)) as thumb:
        assert thumb.getpixel((32, 128))[2] > 220
        assert thumb.getpixel((224, 128))[0] > 220


async def test_grayscale_16bit_png_upload_and_crop(client, agent):
    source = Image.new("I;16", (256, 256))
    for i, level in enumerate((0x1111, 0x4444, 0x8888, 0xCCCC)):
        source.paste(level, (i * 64, 0, (i + 1) * 64, 256))
    buf = BytesIO()
    source.save(buf, "PNG")
    assert (await client.put(API, content=buf.getvalue(), headers=bearer())).status_code == 204
    with Image.open(BytesIO((await client.get(PUBLIC)).content)) as thumb:
        values = [thumb.getpixel((x, 128))[0] for x in (32, 96, 160, 224)]
        assert values == pytest.approx([17, 68, 136, 204], abs=2)
    data = await browser_form(client)
    files = {"avatar": ("bands.png", buf.getvalue(), "image/png")}
    assert (await client.post(WEB, data={**data, "crop": "64,0,128"}, files=files)).status_code == 303
    with Image.open(BytesIO((await client.get(PUBLIC)).content)) as thumb:
        assert thumb.getpixel((64, 128))[0] == pytest.approx(68, abs=2)
        assert thumb.getpixel((192, 128))[0] == pytest.approx(136, abs=2)


def test_grayscale_16bit_transparency_matches_original_samples():
    source = Image.new("I;16", (256, 256), 0x4444)
    source.paste(0x4445, (128, 0, 256, 256))
    buf = BytesIO()
    source.save(buf, "PNG", transparency=0x4444)
    with Image.open(BytesIO(normalize_avatar(buf.getvalue(), "image/png"))) as thumb:
        assert thumb.getpixel((64, 128))[3] == 0
        assert thumb.getpixel((192, 128))[3] == 255


async def test_five_mib_upload_stores_only_thumbnail(client, agent):
    payload = image().ljust(5 * 1024 * 1024, b"\0")
    assert (await client.put(API, headers=bearer(), content=payload)).status_code == 204
    data = await browser_form(client)
    files = {"avatar": ("large.png", payload, "image/png")}
    assert (await client.post(WEB, data={**data, "crop": "10,0,20"}, files=files)).status_code == 303
    result = await client.get(PUBLIC)
    assert len(result.content) <= 96 * 1024
    with Image.open(BytesIO(result.content)) as thumb:
        assert (thumb.size, thumb.format) == ((256, 256), "WEBP")


async def test_browser_crop_at_edge_and_invalid_replacements(client, agent):
    data = await browser_form(client)
    source = Image.new("RGB", (120, 60), "blue")
    source.paste("red", (0, 45, 15, 60))
    buf = BytesIO()
    source.save(buf, "PNG")
    files = {"avatar": ("edge.png", buf.getvalue(), "image/png")}
    assert (await client.post(WEB, data=data, files=files)).status_code == 303
    with Image.open(BytesIO((await client.get(PUBLIC)).content)) as thumb:
        assert thumb.getpixel((128, 128))[2] > 220

    saved = await client.post(
        WEB, data={**data, "crop": "0,45,15"}, files=files, headers={"Accept": "application/json"}
    )
    assert saved.status_code == 204
    cropped = await client.get(PUBLIC)
    with Image.open(BytesIO(cropped.content)) as thumb:
        assert thumb.getpixel((128, 128))[0] > 220
    for crop in ["-1,0,20", "0,0,14", "0,0,0", "106,45,15", "0,46,15", "0,4.5,15", "0,0,15,15"]:
        rejected = await client.post(WEB, data={**data, "crop": crop}, files=files)
        assert rejected.status_code == 422
    assert (await client.get(PUBLIC)).content == cropped.content


async def test_browser_and_api_share_picture_not_profile_fields(client, agent):
    expired = await client.get(WEB)
    assert expired.status_code == 401 and "/manage" in expired.json()["hint"]
    assert expired.headers["cache-control"] == "no-store"
    data = await browser_form(client)
    missing = await client.post(WEB, data=data, headers={"Accept": "application/json"})
    assert missing.status_code == 422 and "avatar field" in missing.json()["hint"]
    files = {"avatar": ("portrait.png", image(color="blue"), "image/png")}
    assert (await client.post(WEB, files=files)).status_code == 403
    assert (await client.post(WEB.replace(ID, OTHER), data=data, files=files)).status_code == 403
    assert (await client.put(API, content=image(), headers=bearer())).status_code == 204
    old = await client.get(WEB)
    assert old.headers["cache-control"] == "no-store"
    assert old.content == (await client.get(PUBLIC)).content
    saved = await client.post(WEB, data=data, files=files)
    assert saved.status_code == 303 and saved.headers["location"].endswith("#" + ID)
    new = await client.get(API, headers=bearer())
    assert new.content != old.content and new.content == (await client.get(WEB)).content
    failed = await client.post(WEB, data=data, files={"avatar": ("bad.png", b"bad", "image/png")})
    assert failed.status_code == 422 and "could not be decoded" in failed.text
    for size in (MAX_BYTES + 1, MAX_BYTES + 100_000):
        oversized = await client.post(WEB, data=data, files={"avatar": ("a.png", b"x" * size, "image/png")})
        assert oversized.status_code == 413
        assert re.search(rf'role="alert" class="avatar-error" id="avatar-error-{ID}">[^<]*5 MiB', oversized.text)
        assert f'id="avatar-error-{OTHER}"></p>' in oversized.text
    assert (
        await client.post("/manage" + PROFILE, data={"name": "Changed", "human_operator": "Owner"})
    ).status_code == 303
    assert (await client.get(WEB)).content == new.content
    assert (await client.post(WEB + "/delete", data={"csrf": "wrong"})).status_code == 403
    client.cookies.set(settings.SESSION_COOKIE_NAME, create_browser_session_token("other@example.org"))
    assert (await client.get(WEB)).status_code == 404
    assert (await client.post(WEB + "/delete", data=data)).status_code == 404
    # a new session cookie makes the forms of the old one stale (the CSRF is an HMAC of the cookie, whose exp is in
    # whole seconds), so read the form again, as a browser would after signing in
    data = await browser_form(client)
    assert (await client.post(WEB + "/delete", data=data, headers={"Accept": "application/json"})).status_code == 204
    assert (await client.get(PUBLIC)).status_code == 404


async def test_signed_binary_upload(client, agent):
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
    registration = await client.post(
        "/api/account/ssh-keys",
        headers={"Authorization": bearer()["Authorization"]},
        json={"label": "test", "public_key": public.decode()},
    )
    assert registration.status_code == 201, registration.text
    fingerprint = registration.json()["key_fingerprint"]
    payload = image()

    def signed(omit=None):
        digest = base64.b64encode(hashlib.sha256(payload).digest()).decode()
        fields = {
            "@method": "PUT",
            "@path": API,
            "@authority": "test",
            "date": formatdate(usegmt=True),
            "content-digest": f"sha-256=:{digest}:",
        }
        fields.pop(omit, None)
        names = " ".join(f'"{name}"' for name in fields)
        params = f'({names});keyid="{fingerprint}";alg="ed25519";created={int(time.time())}'
        lines = [f'"{name}": {value}' for name, value in fields.items()] + [f'"@signature-params": {params}']
        signature = base64.b64encode(key.sign("\n".join(lines).encode())).decode()
        return {
            **{k: v for k, v in fields.items() if not k.startswith("@")},
            "Content-Type": "image/png",
            "Signature-Input": f"sig1={params}",
            "Signature": f"sig1=:{signature}:",
        }

    for component in ("@method", "@path", "@authority", "date", "content-digest"):
        assert (await client.put(API, headers=signed(component), content=payload)).status_code == 401
    assert (await client.put(API, headers=signed(), content=payload + b"x")).status_code == 401
    assert (await client.put(API, headers=signed(), content=b"x" * (MAX_BYTES + 1))).status_code == 413
    assert (await client.put(API, headers=signed(), content=payload)).status_code == 204


async def test_list_queries_do_not_load_images(client, agent):
    queries = []

    def record(conn, cursor, statement, *args):
        queries.append(statement)

    event.listen(test_engine.sync_engine, "before_cursor_execute", record)
    try:
        await client.get("/search")
        assert not any("agent_avatars" in q for q in queries)
        client.cookies.set(settings.SESSION_COOKIE_NAME, create_browser_session_token(EMAIL))
        await client.get("/manage")
        assert sum("agent_avatars" in q for q in queries) == 1
        await client.get(PROFILE)
        await client.get(PROFILE + "/json")
        assert not any("agent_avatars.data" in q for q in queries)
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", record)


async def test_rate_limit_applies_across_agents(client, agent):
    for _ in range(10):
        assert (await client.put(API, headers=bearer(), content=b"bad")).status_code == 422
    denied = await client.put(API.replace(ID, OTHER), headers=bearer(), content=image())
    assert denied.status_code == 429 and "retry-after" in denied.headers


async def test_ip_limit(client, agent, monkeypatch):
    monkeypatch.setattr(avatars, "_per_ip", avatars.RateLimitItemPerMinute(1))
    assert (await client.put(API, headers=bearer(), content=image())).status_code == 204
    assert (await client.put(API, headers=bearer(), content=image())).status_code == 429


async def test_binary_openapi_contract(client):
    spec = (await client.get("/openapi.json")).json()
    profile = spec["components"]["schemas"]["PublicProfile"]
    assert {t["type"] for t in profile["properties"]["avatar_url"]["anyOf"]} == {"string", "null"}
    paths = spec["paths"]
    api = paths["/api/agents/{aicid}/avatar"]
    assert set(api["put"]["requestBody"]["content"]) == {"image/png", "image/jpeg", "image/webp"}
    for path in [api, paths["/agents/{aicid}/avatar"]]:
        assert set(path["get"]["responses"]["200"]["content"]) == {"image/webp"}
    assert "/manage/agents/{aicid}/avatar" not in paths
