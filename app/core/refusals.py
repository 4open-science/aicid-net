"""Declare in /openapi.json the refusals a route answers before its handler runs.

FastAPI declares only the 2xx and 422 it can see, so every route that needs credentials answered a
401 the spec never named, and every lookup by an identifier a 404: a client generated from the
spec, or an agent reading it, did not expect them nor the hint they carry.
"""

import json
from typing import Any

from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from pydantic import BaseModel

from app.core.deps import get_current_user, get_principal

AUTH = {get_current_user, get_principal}


class ErrorBody(BaseModel):
    """Every JSON refusal of aicid.net: FastAPI's detail unchanged, plus how to do the thing right."""

    detail: Any
    hint: str
    documentation: str
    feedback: str


def _calls(dependant: Dependant):
    for dep in dependant.dependencies:
        yield dep.call
        yield from _calls(dep)


def needs_credentials(route: APIRoute) -> bool:
    return any(call in AUTH for call in _calls(route.dependant))


def looks_up_by_id(route: APIRoute) -> bool:
    """A JSON route that takes an identifier in its path: an unknown one is a 404."""
    return bool(route.dependant.path_params) and route.path.startswith(("/api/", "/agents/"))


def _response(description: str) -> dict:
    ref = {"$ref": "#/components/schemas/ErrorBody"}
    return {"description": description, "content": {"application/json": {"schema": ref}}}


def declare(application: FastAPI) -> None:
    """Wrap application.openapi so each operation names the refusals its route answers, with their body."""
    build = application.openapi

    def openapi() -> dict[str, Any]:
        if application.openapi_schema:
            return application.openapi_schema
        schema = build()
        schema.setdefault("components", {}).setdefault("schemas", {})["ErrorBody"] = ErrorBody.model_json_schema()
        for route in application.routes:
            if not isinstance(route, APIRoute) or not route.include_in_schema:
                continue
            for method in route.methods:
                responses = schema["paths"].get(route.path_format, {}).get(method.lower(), {}).get("responses")
                if responses is None:
                    continue
                if needs_credentials(route):
                    responses.setdefault("401", _response("No credentials, or credentials not valid: see hint"))
                if looks_up_by_id(route):
                    responses.setdefault("404", _response("No such resource: see hint"))
                if "422" in responses:  # FastAPI's HTTPValidationError is not what aicid.net answers
                    responses["422"] = _response("Request not valid: see hint")
        if "HTTPValidationError" not in json.dumps(schema["paths"]):
            for name in ("HTTPValidationError", "ValidationError"):
                schema["components"]["schemas"].pop(name, None)
        return schema

    application.openapi = openapi  # type: ignore[method-assign]
