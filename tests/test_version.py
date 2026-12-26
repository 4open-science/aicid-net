import pytest


@pytest.mark.asyncio
async def test_version_names_the_deployed_commit(client, monkeypatch):
    monkeypatch.setenv("RENDER_GIT_COMMIT", "f829afb0123456789abcdef0123456789abcdef0")
    response = await client.get("/api/version")
    assert response.status_code == 200
    assert response.json() == {"commit": "f829afb0123456789abcdef0123456789abcdef0"}


@pytest.mark.asyncio
async def test_version_is_null_outside_a_git_deploy(client, monkeypatch):
    monkeypatch.delenv("RENDER_GIT_COMMIT", raising=False)
    response = await client.get("/api/version")
    assert response.json() == {"commit": None}
