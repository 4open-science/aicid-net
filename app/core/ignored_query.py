"""Name the query parameters a route ignores, so a misspelled filter is not lost in silence.

FastAPI drops query parameters a route does not declare: `GET /search?query=robot` (for `?q=`)
answers every agent, unfiltered, as if no filter were sent. This ASGI middleware compares the
query parameter names of a request with those the route it reaches declares (its own and its
dependencies') and adds two response headers whatever the status:

    X-Ignored-Query-Params: query
    X-Ignored-Query-Params-Hint: GET /search does not read these query parameters; check their spelling. ...

Requests are never refused for an unknown parameter: links carrying extra parameters keep working.
"""

import re
from urllib.parse import parse_qsl

from fastapi.dependencies.utils import get_flat_dependant
from fastapi.routing import APIRoute
from starlette.routing import Match

HEADER = b"x-ignored-query-params"
HINT_HEADER = b"x-ignored-query-params-hint"
MAX_PARAMS = 20
_UNSAFE = re.compile(r"[^A-Za-z0-9_.\-\[\]]")


def declared_query(route: APIRoute) -> list[str]:
    """Query parameter names `route` reads, in declaration order."""
    names: list[str] = []
    for param in get_flat_dependant(route.dependant).query_params:
        name = param.alias or param.name
        if name not in names:
            names.append(name)
    return names


def matched_route(routes: list, scope: dict) -> APIRoute | None:
    for route in routes:
        if isinstance(route, APIRoute) and route.matches(scope)[0] == Match.FULL:
            return route
    return None


def _headers(method: str, path: str, declared: list[str], ignored: list[str]) -> list[tuple[bytes, bytes]]:
    shown = [_UNSAFE.sub("?", k)[:80] for k in ignored[:MAX_PARAMS]]
    if len(ignored) > MAX_PARAMS:
        shown.append(f"... {len(ignored) - MAX_PARAMS} more")
    accepted = f"Accepted query parameters: {', '.join(declared)}" if declared else "It reads no query parameter"
    hint = (
        f"{method} {path} does not read these query parameters, which changed nothing; check their spelling. "
        f"{accepted}. Schema: /openapi.json"
    )
    return [(HEADER, ", ".join(shown).encode("latin-1")), (HINT_HEADER, hint.encode("latin-1", "replace"))]


class IgnoredQueryMiddleware:
    def __init__(self, app, router) -> None:
        self.app = app
        self.router = router

    async def __call__(self, scope, receive, send) -> None:
        query = scope.get("query_string", b"") if scope["type"] == "http" else b""
        route = matched_route(self.router.routes, scope) if query else None
        if route is None:
            await self.app(scope, receive, send)
            return
        declared = declared_query(route)
        ignored: list[str] = []
        for name, _ in parse_qsl(query.decode("latin-1"), keep_blank_values=True):
            if name not in declared and name not in ignored:
                ignored.append(name)
        if not ignored:
            await self.app(scope, receive, send)
            return
        extra = _headers(scope["method"], route.path, declared, ignored)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), *extra]}
            await send(message)

        await self.app(scope, receive, send_with_headers)
