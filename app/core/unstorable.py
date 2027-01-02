"""Refuse values the database cannot hold before any route reads them.

PostgreSQL text holds neither U+0000 nor an unpaired surrogate, and its row ids are 32-bit: such a value
reaching a statement crashes the driver into a bare 500 with no hint. Every route gets `refuse_unstorable_text`
as an application dependency; the refusal is an ordinary 422 validation error, so its hint names the field.
"""

import math
import re
from collections.abc import Iterator
from typing import Annotated, Any

from fastapi import Path, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel
from starlette.datastructures import FormData

from app.core.ignored_fields import model_of

# the id of a work, employment, funding or SSH key in a path
RowId = Annotated[int, Path(le=2**31 - 1)]

NUL = "Value must not contain a NUL character ({}); remove it and resend"
SURROGATE = (
    "Value holds half of a surrogate pair (\\ud800 to \\udfff alone), which is not a character; "
    "send both halves or remove it"
)
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def _fault(value: str, nul: str) -> str | None:
    if "\x00" in value:
        return NUL.format(nul)
    return SURROGATE if _LONE_SURROGATE.search(value) else None


def _declared_strings(model: type[BaseModel], data: Any, loc: tuple) -> Iterator[tuple[tuple, str]]:
    """Every string of a JSON body in a field its model declares; other fields are ignored, not refused."""
    if not isinstance(data, dict):
        return
    for name, field in model.model_fields.items():
        key = field.alias or name
        value = data.get(key)
        sub, _ = model_of(field.annotation)
        for where, item in enumerate(value) if isinstance(value, list) else [(None, value)]:
            at = (*loc, key) if where is None else (*loc, key, where)
            if isinstance(item, str):
                yield at, item
            elif sub is not None:
                yield from _declared_strings(sub, item, at)


def _strings(request: Request) -> Iterator[tuple[tuple, str, str]]:
    """(location, value, how a NUL is written there) for the query and the body FastAPI has parsed."""
    for key, value in request.query_params.multi_items():
        yield ("query", key), key + value, "%00"
    body_field = request.scope["route"].body_field
    if body_field is None:
        return
    # FastAPI reads the body before it runs dependencies, and Starlette keeps what was parsed
    form = getattr(request, "_form", None)
    if isinstance(form, FormData):
        for key, sent in form.multi_items():
            if isinstance(sent, str):
                yield ("body", key), sent, "%00"
        return
    model, _ = model_of(body_field.field_info.annotation)
    if model is not None:
        for loc, value in _declared_strings(model, getattr(request, "_json", None), ("body",)):
            yield loc, value, "\\u0000"


async def refuse_unstorable_text(request: Request) -> None:
    errors = [
        {"type": "string_unstorable", "loc": loc, "msg": msg, "input": value}
        for loc, value, nul in _strings(request)
        if (msg := _fault(value, nul))
    ]
    if errors:
        raise RequestValidationError(errors)


def printable(value: Any) -> Any:
    """The same JSON value with each unpaired surrogate escaped and each non-finite number (NaN, 1e999) written
    as JSON5 writes it, as text: a refusal that quotes one must still encode."""
    if isinstance(value, float) and not math.isfinite(value):
        return "NaN" if math.isnan(value) else "Infinity" if value > 0 else "-Infinity"
    if isinstance(value, str):
        return _LONE_SURROGATE.sub(lambda m: f"\\u{ord(m[0]):04x}", value)
    if isinstance(value, list):
        return [printable(v) for v in value]
    if isinstance(value, dict):
        return {printable(k): printable(v) for k, v in value.items()}
    return value
