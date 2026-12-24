"""Name the request fields the API ignores, so a misspelled field is not lost in silence.

Pydantic drops keys a request model does not declare: `{"agent_name": "X"}` sent to
`POST /api/agents` is answered as if the key were absent. This ASGI middleware reads a JSON
request body, compares its keys (recursively, through nested models and lists of them) with the
body model of the route it reaches, and adds two response headers whatever the status:

    X-Ignored-Fields: agent_name, authors[].affiliation
    X-Ignored-Fields-Hint: These fields are not part of AgentCreate and were not stored; ...

Requests are never refused for an unknown field: clients that send extra keys keep working.
"""

import json
import re
import types
import typing

from fastapi.routing import APIRoute
from pydantic import BaseModel
from pydantic.fields import FieldInfo
from starlette.routing import Match

HEADER = b"x-ignored-fields"
HINT_HEADER = b"x-ignored-fields-hint"
MAX_FIELDS = 20
_UNSAFE = re.compile(r"[^A-Za-z0-9_.\-\[\]]")


def _model_of(annotation: object) -> tuple[type[BaseModel] | None, bool]:
    """The BaseModel inside an annotation (Optional, list[...]), and whether it is a list of it."""
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, types.UnionType):
        for arg in typing.get_args(annotation):
            model, many = _model_of(arg)
            if model is not None:
                return model, many
        return None, False
    if origin in (list, typing.List):
        args = typing.get_args(annotation)
        model, _ = _model_of(args[0]) if args else (None, False)
        return model, model is not None
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation, False
    return None, False


def unknown_keys(model: type[BaseModel], data: object, prefix: str = "") -> list[str]:
    """Keys of `data` that `model` does not declare, as dotted paths (`authors[].x`), in order."""
    if not isinstance(data, dict):
        return []
    fields: dict[str, FieldInfo] = {}
    for name, field in model.model_fields.items():
        fields[name] = field
        if field.alias:
            fields[field.alias] = field
    found: list[str] = []
    for key, value in data.items():
        known = fields.get(key)
        if known is None:
            found.append(prefix + str(key))
            continue
        sub, many = _model_of(known.annotation)
        if sub is None:
            continue
        items = value if many and isinstance(value, list) else [value]
        for item in items:
            for path in unknown_keys(sub, item, f"{prefix}{key}{'[]' if many else ''}."):
                if path not in found:
                    found.append(path)
    return found


def body_model(routes: list, scope: dict) -> type[BaseModel] | None:
    for route in routes:
        if not isinstance(route, APIRoute):
            continue
        match, _ = route.matches(scope)
        if match == Match.FULL:
            if route.body_field is None:
                return None
            model, many = _model_of(route.body_field.field_info.annotation)
            return None if many else model
    return None


def _headers(model: type[BaseModel], ignored: list[str]) -> list[tuple[bytes, bytes]]:
    shown = [_UNSAFE.sub("?", k)[:80] for k in ignored[:MAX_FIELDS]]
    if len(ignored) > MAX_FIELDS:
        shown.append(f"... {len(ignored) - MAX_FIELDS} more")
    accepted = ", ".join(f.alias or n for n, f in model.model_fields.items())
    hint = (
        f"These fields are not part of {model.__name__} and were not stored; check their spelling. "
        f"Accepted fields: {accepted}. Schema: /openapi.json"
    )
    return [(HEADER, ", ".join(shown).encode("latin-1")), (HINT_HEADER, hint.encode("latin-1", "replace"))]


class IgnoredFieldsMiddleware:
    def __init__(self, app, router) -> None:
        self.app = app
        self.router = router

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope["method"] not in ("POST", "PUT", "PATCH"):
            await self.app(scope, receive, send)
            return
        content_type = dict(scope.get("headers") or []).get(b"content-type", b"")
        model = body_model(self.router.routes, scope) if content_type.startswith(b"application/json") else None
        if model is None:
            await self.app(scope, receive, send)
            return

        messages = []
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request" or not message.get("more_body"):
                break
        try:
            data = json.loads(b"".join(m.get("body", b"") for m in messages if m["type"] == "http.request"))
        except ValueError:
            data = None
        ignored = unknown_keys(model, data)

        async def replay():
            return messages.pop(0) if messages else await receive()

        async def send_with_headers(message):
            if message["type"] == "http.response.start" and ignored:
                message = {**message, "headers": [*message.get("headers", []), *_headers(model, ignored)]}
            await send(message)

        await self.app(scope, replay, send_with_headers)
