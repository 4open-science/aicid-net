"""Answer HEAD wherever GET is served, as RFC 9110 9.3.2 requires.

FastAPI registers a `@app.get` route for GET only, so HEAD on a page, SKILL.md or a profile was
refused with 405; link checkers, uptime monitors and agents that probe a URL with HEAD read that as
a dead link. This ASGI middleware runs a HEAD request as GET and sends the GET status and headers
(Content-Length included) without the body. GET routes are safe, so running one for HEAD changes
nothing; on a path with no GET, HEAD gets the same 404 or 405 as GET.
"""

from starlette.types import ASGIApp, Message, Receive, Scope, Send


class HeadAsGetMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "HEAD":
            await self.app(scope, receive, send)
            return

        async def send_without_body(message: Message) -> None:
            if message["type"] == "http.response.body":
                if message.get("more_body", False):
                    return
                message = {"type": "http.response.body", "body": b"", "more_body": False}
            await send(message)

        await self.app({**scope, "method": "GET"}, receive, send_without_body)
