from app.main import app


def test_every_2xx_json_answer_has_a_schema():
    """An empty schema tells agents reading /openapi.json nothing about the answer, or something false."""
    untyped = [
        f"{method.upper()} {path} {code}"
        for path, ops in app.openapi()["paths"].items()
        for method, op in ops.items()
        for code, resp in op.get("responses", {}).items()
        if code.startswith("2") and resp.get("content", {}).get("application/json", {}).get("schema") == {}
    ]
    assert untyped == []
