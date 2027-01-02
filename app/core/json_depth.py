"""Refuse a JSON body nested deeper than any request model goes, before anything parses it.

Python's JSON decoder, Pydantic and the error encoder all recurse once per level: a body such as
`[[[[...]]]]` 5000 levels deep exhausts the interpreter stack and crashes the request into a bare 500
with no hint. No request body of this API nests more than a few levels (a work's list of authors is
three), so a body deeper than MAX_DEPTH answers the same hinted 422 `json_invalid` as a body that is
not JSON at all.
"""

import json

from app.core import errors

MAX_DEPTH = 64


def too_deep_at(body: bytes, limit: int = MAX_DEPTH) -> int | None:
    """The offset of the first bracket that opens level limit + 1, outside strings; None if none does."""
    if body.count(b"[") + body.count(b"{") <= limit:
        return None
    depth, in_string, escaped = 0, False, False
    for at, byte in enumerate(body):
        if in_string:
            if escaped:
                escaped = False
            elif byte == 0x5C:  # backslash
                escaped = True
            elif byte == 0x22:  # quote
                in_string = False
        elif byte == 0x22:
            in_string = True
        elif byte in (0x5B, 0x7B):  # [ {
            depth += 1
            if depth > limit:
                return at
        elif byte in (0x5D, 0x7D):  # ] }
            depth -= 1
    return None


class JsonDepthMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        content_type = dict(scope.get("headers") or []).get(b"content-type", b"") if scope["type"] == "http" else b""
        if not content_type.split(b";")[0].strip().lower().endswith(b"json"):
            await self.app(scope, receive, send)
            return

        messages = []
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request" or not message.get("more_body"):
                break
        at = too_deep_at(b"".join(m.get("body", b"") for m in messages if m["type"] == "http.request"))
        if at is None:

            async def replay():
                return messages.pop(0) if messages else await receive()

            await self.app(scope, replay, send)
            return

        reason = f"arrays and objects nest deeper than {MAX_DEPTH} levels"
        detail = [
            {
                "type": "json_invalid",
                "loc": ["body", at],
                "msg": "JSON decode error",
                "input": {},
                "ctx": {"error": reason},
            }
        ]
        hint = (
            f"The body of {scope['method']} {scope['path']} is not valid JSON for this API: {reason} at character "
            f"{at}, and no request body of aicid.net nests more than a few. Send a JSON object with "
            'Content-Type: application/json (e.g. curl --json \'{"name": "value"}\'); its schema is at /openapi.json.'
        )
        payload = json.dumps(errors._body(detail, hint, errors.TOP)).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 422,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())],
            }
        )
        await send({"type": "http.response.body", "body": payload})
