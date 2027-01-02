"""Refuse a JSON body nested deeper than any request model goes, before anything parses it.

Python's JSON decoder, Pydantic and the error encoder all recurse once per level: a body such as
`[[[[...]]]]` 5000 levels deep exhausts the interpreter stack and crashes the request into a bare 500
with no hint. No request body of this API nests more than a few levels (a work's list of authors is
three), so a body deeper than MAX_DEPTH answers the same hinted 422 `json_invalid` as a body that is
not JSON at all.

It also refuses, with a 400 whose hint names UTF-8, a JSON body Python's decoder cannot read as text
(Latin-1, or a compressed body sent with Content-Encoding, which the server does not undo). The
framework answered both with "There was an error parsing the body" and the untrue hint "Retry the
request": the same bytes fail again.

A JSON body sent with Content-Encoding gzip or deflate is decompressed here (at most MAX_INFLATED bytes)
and handed on without that header; the framework ignored the header, so a compressed body failed and a
plain one labelled gzip was read as is, which it still is. Other encodings (br, zstd) are not decoded.
"""

import json
import zlib

from app.core import errors

MAX_DEPTH = 64
MAX_INFLATED = 10 * 1024 * 1024
INFLATE_WBITS = {"gzip": (31,), "x-gzip": (31,), "deflate": (15, -15)}  # deflate: zlib stream, or raw


def inflate(body: bytes, encoding: str) -> bytes | None:
    """The body decompressed per its Content-Encoding; None if it is not such a stream (left as sent).

    Raises ValueError when it inflates past MAX_INFLATED bytes.
    """
    for wbits in INFLATE_WBITS.get(encoding.lower(), ()):
        inflater = zlib.decompressobj(wbits)
        try:
            out = inflater.decompress(body, MAX_INFLATED + 1)
        except zlib.error:
            continue
        if len(out) > MAX_INFLATED or inflater.unconsumed_tail:
            raise ValueError(f"it inflates past {MAX_INFLATED} bytes")
        if inflater.eof:
            return out
    return None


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
        body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.request")
        headers = dict(scope.get("headers") or [])
        encoding = headers.get(b"content-encoding", b"").decode("latin-1").strip()
        try:
            inflated = inflate(body, encoding)
        except ValueError as e:
            fix = "send a smaller body; no request body of aicid.net needs more than a few kilobytes"
            await _answer(
                send,
                400,
                _refusal(
                    scope["method"], scope["path"], f"sent with Content-Encoding: {encoding} is refused: {e}", fix
                ),
            )
            return
        if inflated is not None:
            body = inflated
            messages = [{"type": "http.request", "body": body, "more_body": False}]
            kept = [(k, v) for k, v in scope["headers"] if k not in (b"content-encoding", b"content-length")]
            scope = {**scope, "headers": kept + [(b"content-length", str(len(body)).encode())]}
            encoding = ""
        undecodable = not_text(body)
        at = None if undecodable else too_deep_at(body)
        if undecodable is None and at is None:

            async def replay():
                return messages.pop(0) if messages else await receive()

            await self.app(scope, replay, send)
            return

        if undecodable is not None:
            await _answer(send, 400, undecodable_refusal(scope["method"], scope["path"], undecodable, encoding))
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
        await _answer(send, 422, errors._body(detail, hint, errors.TOP))


def not_text(body: bytes) -> str | None:
    """Why Python's JSON decoder cannot read this body as text (it reads UTF-8, -16 and -32); None if it can."""
    if not body:
        return None
    encoding = json.detect_encoding(body)
    try:
        body.decode(encoding)
    except UnicodeDecodeError as e:
        return f"byte 0x{e.object[e.start]:02X} at offset {e.start} is not {encoding.upper().replace('-SIG', '')}"
    return None


def undecodable_refusal(method: str, path: str, reason: str, encoding: str) -> dict:
    if encoding and encoding.lower() != "identity":
        fix = (
            f"The body was sent with Content-Encoding: {encoding}, which aicid.net does not decode (it decodes gzip "
            "and deflate): send the JSON uncompressed or gzip-compressed, encoded as UTF-8"
        )
    else:
        fix = "JSON must be encoded as UTF-8 (RFC 8259): re-encode the text as UTF-8, e.g. from Latin-1"
    return _refusal(method, path, f"cannot be read as text: {reason}", fix)


def _refusal(method: str, path: str, fault: str, fix: str) -> dict:
    hint = (
        f"The body of {method} {path} {fault}. {fix[0].upper() + fix[1:]}, with Content-Type: application/json "
        '(e.g. curl --json \'{"name": "value"}\'); its schema is at /openapi.json.'
    )
    return errors._body("There was an error parsing the body", hint, errors.TOP)


async def _answer(send, status: int, body: dict) -> None:
    payload = json.dumps(body).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())],
        }
    )
    await send({"type": "http.response.body", "body": payload})
