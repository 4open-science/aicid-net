"""Optional PATCH fields whose stored values cannot be null.

Omission means "keep the current value", whereas an explicit JSON null is invalid. The default
factory keeps an omitted field out of model_fields_set without advertising a null JSON default.
SkipJsonSchema removes only the null branch from OpenAPI; the validator rejects it at runtime.
Ordinary nullable fields must not use this alias: they still accept null to clear a stored value.
"""

from __future__ import annotations

from typing import Annotated, Any, TypeVar, Union

from pydantic import BeforeValidator, Field
from pydantic.json_schema import SkipJsonSchema
from pydantic_core import PydanticCustomError

T = TypeVar("T")


def _reject_null(value: Any) -> Any:
    if value is None:
        raise PydanticCustomError(
            "null_not_allowed",
            "This field cannot be null; omit it to keep its current value or send a non-null value",
        )
    return value


NonNullPatch = Annotated[
    Union[T, SkipJsonSchema[None]],
    BeforeValidator(_reject_null),
    Field(default_factory=lambda: None),
]
