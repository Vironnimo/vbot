"""Registration and first-use validation of Draft 2020-12 schemas."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from functools import cache
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import SchemaError, ValidationError

_TYPES = {"array", "boolean", "integer", "null", "number", "object", "string"}


# Keywords whose values map names to schemas; the map itself is no schema.
SCHEMA_MAPS = frozenset(
    {"$defs", "definitions", "dependentSchemas", "patternProperties", "properties"}
)
# Keywords whose value is a schema or an array of schemas, in every draft.
_SUBSCHEMA_KEYWORDS = frozenset(
    {
        "additionalItems",
        "additionalProperties",
        "allOf",
        "anyOf",
        "contains",
        "contentSchema",
        "else",
        "if",
        "items",
        "not",
        "oneOf",
        "prefixItems",
        "propertyNames",
        "then",
        "unevaluatedItems",
        "unevaluatedProperties",
    }
)


def map_subschemas(schema: dict[str, Any], visit: Callable[[Any], Any]) -> dict[str, Any]:
    """Transform child schemas only. Data keywords and property names stay literal."""
    result = schema.copy()
    for key, value in schema.items():
        if key in SCHEMA_MAPS or key == "dependencies":
            # Before 2019-09, dependencies mapped names to schemas or name arrays.
            if isinstance(value, dict):
                result[key] = {name: visit(child) for name, child in value.items()}
        elif key in _SUBSCHEMA_KEYWORDS:
            result[key] = (
                [visit(child) for child in value] if isinstance(value, list) else visit(value)
            )
    return result


def _validation_schema(schema: Any) -> Any:
    """Keep the contract validator in force when descending or following a local reference."""
    if not isinstance(schema, dict):
        return schema
    result = map_subschemas(schema, _validation_schema)
    # A $schema at any resource boundary reselects a stock validator without
    # our decimal check. The contract has already chosen Draft 2020-12.
    result.pop("$schema", None)
    return result


def validator_for_schema(schema: Any) -> Draft202012Validator:
    return _validator_class()(_validation_schema(schema))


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
