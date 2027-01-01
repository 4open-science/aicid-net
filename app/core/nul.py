"""Refuse a NUL character in the query string before any route reads it.

PostgreSQL text cannot hold U+0000, so a query value carrying %00 that reaches a filter crashes the
driver into a bare 500 with no hint. Every route gets this check as an application dependency; the
refusal is an ordinary 422 validation error, so its hint names the parameter.
"""

from fastapi import Request
from fastapi.exceptions import RequestValidationError

MSG = "Value must not contain a NUL character (%00); remove it and resend"


async def refuse_nul_query(request: Request) -> None:
    errors = [
        {"type": "string_nul", "loc": ("query", key), "msg": MSG, "input": value}
        for key, value in request.query_params.multi_items()
        if "\x00" in key or "\x00" in value
    ]
    if errors:
        raise RequestValidationError(errors)
