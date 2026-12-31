"""Collect and describe Tool argument and result validation failures."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING, Any

from core.utils.json_schema import validator_for_schema

if TYPE_CHECKING:
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import ValidationError

from core.tools._argument_repair import unrepresentable_number
from core.tools._contract_error import ToolContractError
from core.tools._contract_fields import _closed_root_parameters, _similar_name
from core.tools._schema_reading import (
    declared_parameters,
    field_declarations,
)

JsonObject = dict[str, Any]

# The data field of a successful result that says how the call was read.
CALL_NOTE_FIELD = "note"

_MAX_REPORTED_PROBLEMS = 6
_MAX_HINT_LENGTH = 160
_MAX_RECEIVED_LENGTH = 60


def _argument_problems(
    validator: Draft202012Validator, arguments: Any, unadvertised: Mapping[str, JsonObject]
) -> tuple[list[str], bool]:
    """Return every argument problem as a sentence, and whether names were wrong.

    Names are wrong when a parameter is missing or unknown; the rendered error
    then lists the Tool's parameters.
    """
    schema = validator.schema
    if not isinstance(arguments, dict):
        received = _received(arguments)
        return [f"Arguments must be a JSON object of named parameters; received {received}."], True
    problems: list[str] = []
    unknown: set[str] = set()
    advertised = {key: value for key, value in arguments.items() if key not in unadvertised}
    errors = list(validator.iter_errors(advertised))
    # Before validation, preserve all candidate names. On a valid call only
    # matching branches extend the default-closed root parameter list.
    parameters = _closed_root_parameters(
        schema,
        advertised,
        matches=None
        if errors
        else lambda branch: validator.evolve(schema=branch).is_valid(advertised),
    )
    if parameters is not None:
        for key in arguments:
            if key not in parameters and key not in unadvertised:
                problems.append(_unknown_parameter(key, parameters, arguments))
                unknown.add(key)
    names_matter = bool(unknown)
    supplied = {key: arguments[key] for key in unadvertised if key in arguments}
    if supplied:
        extra = validator_for_schema({"type": "object", "properties": dict(unadvertised)})
        errors.extend(extra.iter_errors(supplied))
    for error in errors:
        best = _best_validation_error(error)
        if best.validator == "required":
            names_matter = True
        for problem in _describe_problem(schema, best, unknown):
            if problem not in problems:
                problems.append(problem)
    return problems, names_matter


def _render_argument_problems(
    tool_name: str, schema: JsonObject, problems: list[str], names_matter: bool
) -> str:
    parameter_line = _parameter_line(tool_name, schema) if names_matter else ""
    if len(problems) == 1 and not parameter_line:
        return f"{tool_name} was not run: {problems[0]}"
    shown = problems[:_MAX_REPORTED_PROBLEMS]
    lines = [f"{tool_name} was not run:", *(f"- {problem}" for problem in shown)]
    if len(problems) > len(shown):
        lines.append(f"- ...and {len(problems) - len(shown)} more.")
    if parameter_line:
        lines.append(parameter_line)
    return "\n".join(lines)


def _parameter_line(tool_name: str, schema: JsonObject) -> str:
    """Return the line listing the Tool's parameters, ``""`` when it has none."""
    parameters, required = declared_parameters(schema)
    if not parameters:
        return ""
    names = ", ".join(f"{name} (required)" if name in required else name for name in parameters)
    return f"{tool_name} parameters: {names}."


def _unknown_parameter(key: str, parameters: tuple[str, ...], arguments: JsonObject) -> str:
    candidates = [name for name in parameters if name not in arguments]
    suggestion = _similar_name(key, candidates)
    hint = f' Did you mean "{suggestion}"?' if suggestion else ""
    return f'"{key}" is not a parameter.{hint}'


def ignored_fields_note(tool_name: str, names: Collection[str]) -> str:
    """Return the note that unknown fields of a call had no effect."""
    quoted = [json.dumps(name, ensure_ascii=False) for name in names]
    listed = quoted[0] if len(quoted) == 1 else f"{', '.join(quoted[:-1])} and {quoted[-1]}"
    if len(quoted) == 1:
        return f"{listed} had no effect: {tool_name} has no such parameter."
    return f"{listed} had no effect: {tool_name} has no such parameters."


def _describe_problem(root_schema: Any, error: ValidationError, unknown: set[str]) -> list[str]:
    field = _field_name(error.absolute_path)
    subject = field or "The arguments"
    keyword = error.validator
    expected = error.validator_value
    instance = error.instance
    if keyword == "required" and isinstance(instance, dict) and isinstance(expected, list):
        properties = error.schema.get("properties", {}) if isinstance(error.schema, dict) else {}
        return [
            _missing_parameter(_field_name([*error.absolute_path, name]), properties.get(name))
            for name in expected
            if name not in instance
        ]
    if keyword == "additionalProperties" and isinstance(instance, dict):
        # A closed branch may forbid a name another branch declares. Suppress
        # only names already reported as unknown to the entire Tool.
        branch = error.schema if isinstance(error.schema, Mapping) else {}
        return [
            f"{_field_name([*error.absolute_path, key])} is not a known field of {subject}."
            for key in instance
            if (error.absolute_path or key not in unknown) and not field_declarations(branch, key)
        ]
    if keyword == "type":
        if expected == "number" and unrepresentable_number(instance):
            return [
                f"{subject} cannot represent {_received(instance)} exactly as a number. "
                "Round it only if the request allows it."
            ]
        default_hint = _optional_property_default_hint(root_schema, error)
        return [
            f"{subject} must be {_expected_types(expected)}; received {_received(instance)}"
            f"{default_hint}."
        ]
    if keyword == "enum" and isinstance(expected, list):
        options = ", ".join(json.dumps(option, ensure_ascii=False) for option in expected)
        string_options = [option for option in expected if isinstance(option, str)]
        suggestion = (
            _similar_name(instance, string_options)
            if isinstance(instance, str) and string_options
            else None
        )
        hint = f' Did you mean "{suggestion}"?' if suggestion else ""
        return [f"{subject} must be one of {options}; received {_received(instance)}.{hint}"]
    if keyword == "const":
        return [f"{subject} must be {json.dumps(expected, ensure_ascii=False)}."]
    bounds = {
        "minimum": "at least",
        "exclusiveMinimum": "greater than",
        "maximum": "at most",
        "exclusiveMaximum": "less than",
    }
    if keyword in bounds:
        return [f"{subject} must be {bounds[keyword]} {expected}; received {_received(instance)}."]
    if keyword in ("minLength", "minItems") and expected == 1:
        return [f"{subject} must not be empty."]
    if keyword == "minLength":
        return [f"{subject} must be at least {expected} characters long."]
    if keyword == "maxLength" and isinstance(instance, str):
        return [f"{subject} must be at most {expected} characters long; received {len(instance)}."]
    if keyword == "minItems" and isinstance(instance, list):
        return [f"{subject} needs at least {expected} items; received {len(instance)}."]
    if keyword == "maxItems" and isinstance(instance, list):
        return [f"{subject} allows at most {expected} items; received {len(instance)}."]
    if keyword == "uniqueItems":
        return [f"{subject} must not repeat items."]
    if keyword == "pattern":
        if expected == r".*\S.*":
            return [f"{subject} must not be blank; received {_received(instance)}."]
        return [f"{subject} must match the pattern {expected}; received {_received(instance)}."]
    message = error.message.rstrip(".")
    return [f"{subject}: {message}." if field else f"{message}."]


def _missing_parameter(field: str, property_schema: Any) -> str:
    options = property_schema.get("enum") if isinstance(property_schema, dict) else None
    if isinstance(options, list) and options:
        # The valid values say what to send; a description cut to its first
        # sentence can stop mid-list (an action described value by value).
        named = ", ".join(json.dumps(option, ensure_ascii=False) for option in options)
        return f"{field} is required: one of {named}."
    description = property_schema.get("description") if isinstance(property_schema, dict) else None
    if not isinstance(description, str) or not description.strip():
        return f"{field} is required."
    hint = description.strip()
    sentence_end = hint.find(". ")
    if sentence_end >= 0:
        hint = hint[: sentence_end + 1]
    if len(hint) > _MAX_HINT_LENGTH:
        hint = hint[: _MAX_HINT_LENGTH - 3].rstrip() + "..."
    if not hint.endswith((".", "?", "!")):
        hint += "."
    return f"{field} is required: {hint}"


def _field_name(path: Any) -> str:
    """Keep ordinary paths short, quoting literal keys that look like path syntax."""
    name = ""
    bracketed = False
    for segment in path:
        if isinstance(segment, int):
            name += f"[{segment}]"
        elif not segment or not segment.isprintable() or any(c in segment for c in '.[]"\\/'):
            bracketed = True
            name += f"[{json.dumps(segment, ensure_ascii=not segment.isprintable())}]"
        else:
            name += f".{segment}"
    if bracketed:
        return "arguments" + name
    return f'"{name.removeprefix(".")}"' if name else ""


def _expected_types(expected: Any) -> str:
    names = [expected] if isinstance(expected, str) else list(expected or [])
    articles = {
        "string": "a string",
        "integer": "an integer",
        "number": "a number",
        "boolean": "a boolean",
        "array": "an array",
        "object": "an object",
        "null": "null",
    }
    return " or ".join(articles.get(str(name), str(name)) for name in names)


def _received(value: Any) -> str:
    if isinstance(value, dict):
        return "an object"
    if isinstance(value, list):
        return "an array"
    text = json.dumps(value, ensure_ascii=False)
    if isinstance(value, str) and len(text) > _MAX_RECEIVED_LENGTH:
        return text[: _MAX_RECEIVED_LENGTH - 4] + '..."'
    return text


def _validate_result_data(validator: Draft202012Validator, data: Any) -> None:
    errors = iter(validator.iter_errors(data))
    error = next(errors, None)
    if error is None:
        return

    # A handler can supply its own call note. Allow the reserved string only as
    # an extra root field, never to hide a constraint (including through a $ref).
    def extra_field(problem: ValidationError) -> bool:
        return (
            not problem.absolute_path
            and problem.validator in ("additionalProperties", "unevaluatedProperties")
            and problem.validator_value is False
        )

    if (
        isinstance(data, dict)
        and isinstance(data.get(CALL_NOTE_FIELD), str)
        and extra_field(error)
        and all(extra_field(problem) for problem in errors)
        and validator.is_valid({k: v for k, v in data.items() if k != CALL_NOTE_FIELD})
    ):
        return
    best = _best_validation_error(error)
    path = _format_path(best.absolute_path)
    keyword = best.validator if isinstance(best.validator, str) else "schema"
    message = (
        _format_type_validation_error(validator.schema, best)
        if best.validator == "type"
        else best.message
    )
    raise ToolContractError(f"data{path}: {message} [{keyword}]")


def _format_type_validation_error(root_schema: Any, error: ValidationError) -> str:
    expected = error.validator_value
    if isinstance(expected, str):
        expected_types = [expected]
    elif isinstance(expected, list):
        expected_types = [str(item) for item in expected]
    else:
        expected_types = [str(expected)]
    expected_text = " or ".join(f"JSON {item}" for item in expected_types)
    received_text = _describe_json_value(error.instance)
    default_hint = _optional_property_default_hint(root_schema, error)
    return f"expected {expected_text}, received {received_text}{default_hint}"


def _describe_json_value(value: Any) -> str:
    if value is None:
        return "JSON null"
    if isinstance(value, bool):
        return f"JSON boolean {json.dumps(value)}"
    if isinstance(value, str):
        return f"JSON string {json.dumps(value, ensure_ascii=False)}"
    if isinstance(value, int):
        return f"JSON integer {value}"
    if isinstance(value, float):
        return f"JSON number {value}"
    if isinstance(value, list):
        return "JSON array"
    if isinstance(value, dict):
        return "JSON object"
    return type(value).__name__


def _optional_property_default_hint(root_schema: Any, error: ValidationError) -> str:
    if not isinstance(error.schema, dict) or "default" not in error.schema:
        return ""

    schema_path = tuple(error.absolute_schema_path)
    for index in range(len(schema_path) - 2, -1, -1):
        if schema_path[index] != "properties":
            continue
        property_name = schema_path[index + 1]
        parent_schema = _schema_node_at_path(root_schema, schema_path[:index])
        if not isinstance(parent_schema, dict):
            continue
        required = parent_schema.get("required", [])
        if isinstance(required, list) and property_name not in required:
            default = json.dumps(error.schema["default"], ensure_ascii=False)
            return f"; omit this optional field to use its default {default}"
    return ""


def _schema_node_at_path(root_schema: Any, path: tuple[Any, ...]) -> Any:
    node = root_schema
    for segment in path:
        if isinstance(node, dict):
            if segment not in node:
                return None
            node = node[segment]
            continue
        if isinstance(node, list) and isinstance(segment, int) and 0 <= segment < len(node):
            node = node[segment]
            continue
        return None
    return node


def _best_validation_error(error: ValidationError) -> ValidationError:
    if not error.context:
        return error
    leaves: list[ValidationError] = []
    pending = list(error.context)
    while pending:
        candidate = pending.pop(0)
        if candidate.context:
            pending.extend(candidate.context)
        else:
            leaves.append(candidate)
    if not leaves:
        return error
    # ``anyOf``/``oneOf`` reports every branch. Discard complete alternatives
    # whose discriminator does not match the supplied value; otherwise an
    # error from an unrelated operation can hide the actionable error in the
    # selected branch.
    mismatched_alternatives = {
        prefix
        for leaf in leaves
        if leaf.validator in ("const", "enum")
        for prefix in _alternative_prefixes(tuple(leaf.absolute_schema_path))
    }
    matching_leaves = [
        leaf
        for leaf in leaves
        if not any(
            tuple(leaf.absolute_schema_path)[: len(prefix)] == prefix
            for prefix in mismatched_alternatives
        )
    ]
    if matching_leaves:
        leaves = matching_leaves
    elif mismatched_alternatives:
        return error
    return sorted(
        leaves,
        key=lambda item: (
            -len(item.absolute_path),
            _format_path(item.absolute_path),
            str(item.validator),
            item.message,
        ),
    )[0]


def _alternative_prefixes(path: tuple[Any, ...]) -> list[tuple[Any, ...]]:
    prefixes: list[tuple[Any, ...]] = []
    for index, segment in enumerate(path[:-1]):
        if segment in {"anyOf", "oneOf"} and isinstance(path[index + 1], int):
            prefixes.append(path[: index + 2])
    return prefixes


def _format_path(path: Any) -> str:
    """JSON Pointer keeps array indices separate from literal brackets in keys."""
    return "".join("/" + str(segment).replace("~", "~0").replace("/", "~1") for segment in path)
