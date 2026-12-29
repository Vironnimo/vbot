"""Registration and first-use validation of Draft 2020-12 schemas."""

from __future__ import annotations

import re
from collections.abc import Iterator
from functools import cache
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import SchemaError, ValidationError

_TYPES = {"array", "boolean", "integer", "null", "number", "object", "string"}


def validator_for_schema(schema: Any) -> Draft202012Validator:
    # Following a local $ref to a root with an explicit dialect makes
    # jsonschema select its stock validator again. The validator already
    # supplies this dialect, so omit the redundant selector in its own copy.
    if (
        isinstance(schema, dict)
        and schema.get("$schema") == "https://json-schema.org/draft/2020-12/schema"
    ):
        schema = {key: value for key, value in schema.items() if key != "$schema"}
    return _validator_class()(schema)


@cache
def _validator_class() -> type[Draft202012Validator]:
    from jsonschema import Draft202012Validator, validators

    validator: type[Draft202012Validator] = validators.extend(
        Draft202012Validator, {"multipleOf": _multiple_of}
    )
    return validator


def _multiple_of(
    validator: Any, step: int | float, instance: Any, _schema: Any
) -> Iterator[ValidationError]:
    """Use the exact ratio of the JSON numbers, without an epsilon or float division."""
    if not validator.is_type(instance, "number"):
        return
    from fractions import Fraction

    from jsonschema.exceptions import ValidationError

    def exact(value: int | float) -> Fraction:
        return Fraction(str(value)) if isinstance(value, float) else Fraction(value)

    if exact(instance) % exact(step):
        yield ValidationError(f"{instance!r} is not a multiple of {step}")


def _plain_schema(schema: Any) -> bool:
    """Recognize valid shapes used in registrations. Delegate every other shape."""
    if isinstance(schema, bool):
        return True
    if not isinstance(schema, dict):
        return False
    for key, value in schema.items():
        match key:
            case "type":
                if isinstance(value, str) and value in _TYPES:
                    continue
                if not isinstance(value, list) or not value:
                    return False
                if not all(isinstance(v, str) and v in _TYPES for v in value) or len(
                    set(value)
                ) != len(value):
                    return False
            case "properties" | "$defs":
                if not isinstance(value, dict) or not all(
                    isinstance(name, str) and _plain_schema(child) for name, child in value.items()
                ):
                    return False
            case "items" | "additionalProperties" | "if" | "then" | "else" | "not":
                if not _plain_schema(value):
                    return False
            case "allOf" | "anyOf" | "oneOf":
                if not isinstance(value, list) or not value or not all(map(_plain_schema, value)):
                    return False
            case "required":
                if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                    return False
                if len(set(value)) != len(value):
                    return False
            case "title" | "description" | "format" | "contentMediaType":
                if not isinstance(value, str):
                    return False
            case "pattern":
                if not isinstance(value, str):
                    return False
                try:
                    re.compile(value)
                except re.error:
                    return False
            case "enum" | "examples":
                if not isinstance(value, list):
                    return False
            case "default" | "const":
                pass  # The meta-schema imposes no constraint on these values.
            case (
                "minItems"
                | "maxItems"
                | "minLength"
                | "maxLength"
                | "minProperties"
                | "maxProperties"
            ):
                if type(value) is not int or value < 0:
                    return False
            case "minimum" | "maximum" | "exclusiveMinimum" | "exclusiveMaximum":
                if type(value) not in (int, float):
                    return False
            case "uniqueItems":
                if not isinstance(value, bool):
                    return False
            case _:
                return False
    return True


def schema_error(schema: Any) -> SchemaError | None:
    if _plain_schema(schema):
        return None
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import SchemaError

    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as error:
        return error
    return None


def check_schema(schema: Any) -> None:
    if (error := schema_error(schema)) is not None:
        raise error
