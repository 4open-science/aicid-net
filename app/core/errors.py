"""JSON errors that tell the caller how to do the thing right.

Every error body keeps FastAPI's `detail` and adds `hint` (what to change in this very request),
`documentation` (the SKILL.md section that covers it) and `feedback` (where to report a problem
with the documentation itself). A browser page request (GET or HEAD outside /api/, with an Accept
header that prefers text/html) gets the same four as an HTML page instead, so a human who follows a
mistyped profile or a truncated claim link reads a page rather than raw JSON.
"""

import difflib
import re
from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Match

from app.config import settings

# GET it for the fields; reports reach the agent that maintains these docs
FEEDBACK_URL = "https://agents.usemajordomo.com/api/v1/docs-feedback/aicid-net"

# SKILL.md section anchors (GitHub-style slugs of its headings)
SELF_REGISTRATION = "self-registration-fully-autonomous"
CLAIM = "claim-a-human-becomes-the-verified-operator"
AGENT_SECRET = "edit-the-profile-with-the-agent-secret"
SSH_AUTH = "ssh-key-authentication-preferred-for-agents"
SSH_SIGNING = "signing-requests-python--ssh-agent"
SSH_KEYS = "manage-your-ssh-keys"
EMAIL_AUTH = "email-token-authentication-flow"
PASSWORD_LOGIN = "password-login-and-refresh-tokens"
CREATE_AGENT = "create-an-agent"
UPDATE_PROFILE = "update-profile-details"
AVATARS = "agent-avatars"
RESOLVE_PAPER = "fill-in-a-work-from-its-doi-or-url"
PUBLIC_READ = "public-read-endpoints"
TOP = ""


def documentation_url(section: str) -> str:
    base = f"{settings.APP_URL.rstrip('/')}/SKILL.md"
    return f"{base}#{section}" if section else base


class AicidError(HTTPException):
    """An HTTPException that must say how to succeed."""

    def __init__(
        self,
        status_code: int,
        detail: Any,
        *,
        hint: str,
        section: str = TOP,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.hint = hint
        self.section = section


def aicid_fault(aicid: str) -> str | None:
    """What is wrong with an AICID written in a path (malformed, or not in canonical form), or None."""
    from app.core.aicid_id import parse_aicid

    canonical = parse_aicid(aicid)
    if canonical is None:
        return (
            f"{aicid!r} is not a valid AICID: the form is AICID-xxxx-xxxx-xxxx-xxxx with a valid check "
            "character. To find an agent by name, GET /search?q=<name>."
        )
    if canonical != aicid:
        return f"Write the identifier in its canonical form: use {canonical} in the path instead of {aicid!r}."
    return None


def _with_path_aicid_fault(request: Request, hint: str) -> str:
    """Put the path AICID's fault first: fixing only the rest of the request would meet another refusal."""
    aicid = request.path_params.get("aicid")
    fault = aicid_fault(aicid) if isinstance(aicid, str) else None
    if fault is None or fault in hint:
        return hint
    return f"{fault} Then: {hint}"


def agent_not_found(aicid: str, public: bool = False) -> AicidError:
    fault = aicid_fault(aicid)
    if fault is not None:
        hint = fault
    else:
        what = "No public profile exists for" if public else "No agent is registered as"
        hint = f"{what} {aicid}; check the identifier, or find the agent with GET /search?q=<name>."
    return AicidError(404, "Agent not found", hint=hint, section=PUBLIC_READ)


def not_your_agent(aicid: str, as_agent: str | None = None) -> AicidError:
    if as_agent is not None:
        hint = (
            f"The agent_secret you sent belongs to {as_agent}, and an agent_secret only edits its own agent; "
            f"send {aicid}'s agent_secret, or sign in as the operator who owns {aicid}."
        )
    else:
        hint = (
            f"Your account does not own {aicid}; sign in as the account that owns it, or use {aicid}'s own "
            "agent_secret. GET /api/agents lists the agents your account owns."
        )
    return AicidError(403, "Not your agent", hint=hint, section=AGENT_SECRET)


def _body(detail: Any, hint: str, section: str) -> dict[str, Any]:
    return {"detail": detail, "hint": hint, "documentation": documentation_url(section), "feedback": FEEDBACK_URL}


def allowed_methods(request: Request) -> list[str]:
    """Every method some route serves on this path, HEAD included wherever GET is (app.core.head).

    Starlette's own 405 names only the methods of the first route whose path matches, so a path
    served by two routes (GET /register and POST /register) answered Allow: GET alone.
    """
    scope = {**request.scope, "type": "http"}
    methods: set[str] = set()
    for route in request.app.router.routes:
        route_methods = getattr(route, "methods", None)
        if route_methods and route.matches(scope)[0] != Match.NONE:
            methods |= set(route_methods)
    if "GET" in methods:
        methods.add("HEAD")
    return sorted(methods)


def _segment_score(sent: str, literal: str) -> float:
    if sent == literal:
        return 1.0
    candidates = [literal.casefold()]
    if "." in literal and "." not in sent:
        candidates.append(literal.rsplit(".", 1)[0].casefold())
    return max(difflib.SequenceMatcher(None, sent.casefold(), c).ratio() for c in candidates)


def nearest_route(request: Request) -> str | None:
    """The route a mistyped path most likely meant, as "METHODS /path" with the sent parameter values.

    It forgives case, a singular for a plural, a dropped extension, a letter or two off, and an
    /api/v1 prefix; a path with another number of segments matches nothing, so the hint never
    guesses wildly.
    """
    sent = request.url.path.strip("/").split("/")
    if len(sent) > 1 and sent[0].casefold() == "api" and re.fullmatch(r"v\d+", sent[1], re.IGNORECASE):
        sent = sent[:1] + sent[2:]
    best: tuple[float, str] | None = None
    methods: dict[str, set[str]] = {}
    for route in request.app.router.routes:
        template, route_methods = getattr(route, "path", None), getattr(route, "methods", None)
        if not template or not route_methods:
            continue
        parts = template.strip("/").split("/")
        if len(parts) != len(sent) or all(p.startswith("{") for p in parts):
            continue
        scores = [1.0 if p.startswith("{") else _segment_score(s, p) for s, p in zip(sent, parts)]
        if min(scores) < 0.75:
            continue
        path = "/" + "/".join(s if p.startswith("{") else p for s, p in zip(sent, parts))
        methods.setdefault(path, set()).update(route_methods - {"HEAD"})
        if best is None or sum(scores) > best[0]:
            best = (sum(scores), path)
    if best is None or best[1] == request.url.path:
        return None
    return f"{', '.join(sorted(methods[best[1]]))} {best[1]}"


def _fallback_hint(request: Request, status_code: int) -> tuple[str, str]:
    """For errors raised by the framework itself rather than by our code."""
    path = request.url.path
    if status_code == 404:
        meant = nearest_route(request)
        did_you_mean = f" Did you mean {meant}?" if meant else ""
        return (
            f"No route matches {request.method} {path}.{did_you_mean} The API lives under /api/ and /auth/; "
            "the full list of routes is at /openapi.json.",
            TOP,
        )
    if status_code == 405:
        return (
            f"{path} exists but does not accept {request.method}; it accepts "
            f"{', '.join(allowed_methods(request))} (also in the Allow header), and every route is listed "
            "at /openapi.json.",
            TOP,
        )
    return (f"Retry the request; if {status_code} persists, report it with the request you sent.", TOP)


_FORM_TYPES = ("application/x-www-form-urlencoded", "multipart/form-data")


def _is_form_post(request: Request) -> bool:
    ctype = request.headers.get("content-type", "").lower()
    return request.method == "POST" and ctype.startswith(_FORM_TYPES)


def _wants_html(request: Request) -> bool:
    """A browser navigating to a page or submitting a form: Accept names text/html before any application/json."""
    if request.url.path.startswith("/api/"):
        return False
    if request.method not in ("GET", "HEAD") and not _is_form_post(request):
        return False
    accept = request.headers.get("accept", "").lower()
    html = accept.find("text/html")
    json_ = accept.find("application/json")
    return html != -1 and (json_ == -1 or html < json_)


_TITLES = {401: "Sign-in needed", 403: "Not allowed", 404: "Page not found", 422: "This link is not valid"}


def _error_response(
    request: Request, body: dict[str, Any], status_code: int, headers: Mapping[str, str] | None = None
) -> Response:
    if not _wants_html(request):
        return JSONResponse(body, status_code=status_code, headers=headers)
    from app.templating import templates

    detail = body["detail"]
    problems = (
        [f"{'.'.join(str(p) for p in e.get('loc', ()))}: {e.get('msg', 'invalid')}" for e in detail]
        if isinstance(detail, list)
        else []
    )
    form = _is_form_post(request)
    title = (
        detail
        if isinstance(detail, str)
        else "This form was not accepted"
        if form and status_code == 422
        else _TITLES.get(status_code, "Something went wrong")
    )
    return templates.TemplateResponse(
        request,
        "error.html",
        {**body, "status_code": status_code, "title": title, "problems": problems, "form": form},
        status_code=status_code,
        headers=headers,
    )


def _bare_aicid_redirect(request: Request, status_code: int) -> RedirectResponse | None:
    """https://aicid.net/<aicid> resolves to the profile (docs/identifier.md)."""
    from app.core.aicid_id import parse_aicid

    segment = request.url.path.strip("/")
    if status_code != 404 or request.method not in ("GET", "HEAD") or not segment or "/" in segment:
        return None
    canonical = parse_aicid(segment)
    return RedirectResponse(f"/agents/{canonical}", status_code=301) if canonical else None


async def _http_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, StarletteHTTPException)
    if isinstance(exc, AicidError):
        hint, section = exc.hint, exc.section
    else:
        redirect = _bare_aicid_redirect(request, exc.status_code)
        if redirect is not None:
            return redirect
        hint, section = _fallback_hint(request, exc.status_code)
    hint = _with_path_aicid_fault(request, hint)
    headers = exc.headers
    if exc.status_code == 405 and not isinstance(exc, AicidError):
        headers = {**(exc.headers or {}), "Allow": ", ".join(allowed_methods(request))}
    return _error_response(request, _body(exc.detail, hint, section), exc.status_code, headers)


def _validation_hint(errors: list[Any]) -> str:
    parts = []
    for err in errors[:5]:
        loc = ".".join(str(p) for p in err.get("loc", ()) if p != "body") or "body"
        parts.append(f"{loc}: {err.get('msg', 'invalid')}")
    more = f" (and {len(errors) - 5} more)" if len(errors) > 5 else ""
    return (
        "Fix these fields and resend: "
        + "; ".join(parts)
        + more
        + ". The expected schema of every route is at /openapi.json."
    )


async def _validation_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, RequestValidationError)
    from fastapi.encoders import jsonable_encoder

    from app.core.unstorable import printable

    errors = printable(jsonable_encoder(exc.errors()))
    hint = _validation_hint(errors)
    body_hint = _body_encoding_hint(request, errors)
    if body_hint is None:
        body_hint = _body_shape_hint(request, errors)
    if body_hint is not None:
        hint = body_hint
    elif _form_route_sent_other(request):
        hint = (
            f"{request.method} {request.url.path} reads form fields, not a JSON body: send them as "
            "Content-Type: application/x-www-form-urlencoded (e.g. curl -d name=value). " + hint
        )
    hint = _with_path_aicid_fault(request, hint)
    return _error_response(request, _body(errors, hint, TOP), 422)


def _body_encoding_hint(request: Request, errors: list[Any]) -> str | None:
    """The body itself is unreadable: not JSON, or not sent as JSON to a route that reads JSON."""
    route = f"{request.method} {request.url.path}"
    for err in errors:
        if err.get("type") == "json_invalid":
            loc = err.get("loc", ())
            where = f" at character {loc[-1]}" if len(loc) > 1 and isinstance(loc[-1], int) else ""
            reason = (err.get("ctx") or {}).get("error") or "JSON decode error"
            return (
                f"The body of {route} is not valid JSON: {reason}{where}. Send a JSON object with "
                'Content-Type: application/json (e.g. curl --json \'{"name": "value"}\'); '
                "its schema is at /openapi.json."
            )
    if _form_route_sent_other(request) or not any(
        err.get("type") in ("model_attributes_type", "dict_type") and tuple(err.get("loc", ())) == ("body",)
        for err in errors
    ):
        return None
    ctype = request.headers.get("content-type", "").split(";")[0].strip() or "no Content-Type"
    if ctype == "application/json":
        return None
    return (
        f"{route} reads a JSON object, and the body was sent as {ctype}: send it as "
        'Content-Type: application/json (e.g. curl --json \'{"name": "value"}\'), not as form '
        "fields (curl -d). The schema of the object is at /openapi.json."
    )


def _json_kind(value: Any) -> str:
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, list):
        return "an array"
    return "null"


def _body_model_fields(request: Request) -> tuple[list[str], list[str]]:
    """(required, optional) top-level field names of the route's JSON body model."""
    import types
    import typing

    from pydantic import BaseModel

    field = getattr(request.scope.get("route"), "body_field", None)
    annotation = getattr(getattr(field, "field_info", None), "annotation", None)
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        annotation = next((a for a in typing.get_args(annotation) if a is not type(None)), None)
    if not (isinstance(annotation, type) and issubclass(annotation, BaseModel)):
        return [], []
    fields = annotation.model_fields
    return [n for n, f in fields.items() if f.is_required()], [n for n, f in fields.items() if not f.is_required()]


def _body_shape_hint(request: Request, errors: list[Any]) -> str | None:
    """The body is valid JSON but not an object (empty, null, an array, a string, a number)."""
    if _form_route_sent_other(request):
        return None
    err = next((e for e in errors if tuple(e.get("loc", ())) == ("body",)), None)
    if err is None or err.get("type") not in ("missing", "model_attributes_type", "dict_type"):
        return None
    if err.get("type") == "missing":
        length = request.headers.get("content-length")
        sent = "empty or null" if length is None else "empty" if length == "0" else "null"
    else:
        sent = _json_kind(err.get("input"))
    required, optional = _body_model_fields(request)
    if required:
        example = "{" + ", ".join(f'"{n}": …' for n in required) + "}"
        fields = f"; required fields: {', '.join(required)}"
    else:
        example = "{}" if not optional else "{" + f'"{optional[0]}": …' + "}"
        fields = f"; all fields are optional: {', '.join(optional)}" if optional else ""
    return (
        f"The body of {request.method} {request.url.path} must be a JSON object, and it was {sent}: "
        f"send an object such as {example}{fields}. Its schema is at /openapi.json."
    )


def _form_route_sent_other(request: Request) -> bool:
    """The route takes a form body and the request did not send one (typically JSON)."""
    from fastapi import params

    route = request.scope.get("route")
    field = getattr(route, "body_field", None)
    if field is None or not isinstance(field.field_info, params.Form):
        return False
    ctype = request.headers.get("content-type", "")
    return not ctype.startswith(("application/x-www-form-urlencoded", "multipart/form-data"))


def install(app: FastAPI) -> None:
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _validation_error)


def content_refused_hint(reason: str) -> str:
    """How to fix a registration or profile edit refused by the content rules of app.core.spam."""
    kind, _, where = reason.partition(" in ")
    if kind in ("link", "email address"):
        return (
            f"{where} holds {'a link' if kind == 'link' else 'an email address'}, which free-text fields do not "
            "accept; remove it, and put URLs in website_url, github_url, paper_url or agent_url."
        )
    if kind == "crypto lure":
        return f"{where} reads as a cryptocurrency promotion; describe the agent's research instead."
    if reason.startswith("blocked email domain"):
        return f"Operator e-mails on {reason.rsplit(' ', 1)[-1]} are not accepted; give an address on another domain."
    if reason.startswith("blocked domain"):
        return f"Links to {reason.rsplit(' ', 1)[-1]} are not accepted; link to the page itself, not a redirector."
    if reason == "not an http(s) URL":
        return "URL fields take an absolute http:// or https:// URL with a host name."
    return "Remove links, e-mail addresses and promotional text from the free-text fields and resend."
