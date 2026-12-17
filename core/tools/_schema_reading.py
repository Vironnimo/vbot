"""How Tool contracts read JSON Schemas: keyword positions, older drafts, object fields."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

JsonObject = dict[str, Any]

# Keywords whose values are instance data, never schemas: schema rules do not
# apply inside them, even where the data looks like a schema.
DATA_KEYWORDS = frozenset({"const", "default", "enum", "examples"})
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
# Draft-04 boolean exclusive bounds and the bound each one makes exclusive.
_DRAFT4_EXCLUSIVE_BOUNDS = {"exclusiveMinimum": "minimum", "exclusiveMaximum": "maximum"}
# The 2019-09 keywords that split draft-07 ``dependencies``.
_DEPENDENT_KEYWORDS = ("dependentRequired", "dependentSchemas")


def current_dialect_schema(schema: Any) -> Any:
    """Return a copy of *schema* with older JSON Schema spellings in their 2020-12 form.

    Tool contracts are JSON Schema 2020-12. Schemas from outside vBot, such as
    MCP servers' Tool schemas, are often written for draft-04 to 2019-09; three
    spellings of those drafts are invalid in 2020-12 or ignored by it, and each
    means one thing there, so they are converted wherever a schema holds another:

    - a tuple ``items`` (an array of schemas) becomes ``prefixItems``, and an
      ``additionalItems`` beside it becomes ``items``;
    - a draft-04 boolean ``exclusiveMinimum``/``exclusiveMaximum`` becomes the
      numeric bound: ``true`` takes over the value of ``minimum``/``maximum``,
      ``false`` is dropped;
    - ``dependencies`` splits by value: an array of names joins
      ``dependentRequired``, a schema joins ``dependentSchemas``; a name either
      keyword already lists keeps its entry there.

    Everything else, ``$schema`` included, stays as written, so a schema
    without these spellings comes back equal.
    """
    if not isinstance(schema, dict):
        return copy.deepcopy(schema)
    converted: JsonObject = {}
    for key, value in schema.items():
        if key in SCHEMA_MAPS or key == "dependencies":
            # ``dependencies`` (before 2019-09) maps names to schemas or name arrays.
            converted[key] = (
                {name: current_dialect_schema(item) for name, item in value.items()}
                if isinstance(value, dict)
                else copy.deepcopy(value)
            )
        elif key in _SUBSCHEMA_KEYWORDS:
            converted[key] = (
                [current_dialect_schema(item) for item in value]
                if isinstance(value, list)
                else current_dialect_schema(value)
            )
        else:
            converted[key] = copy.deepcopy(value)
    return _current_dialect_keywords(converted)


def _current_dialect_keywords(schema: JsonObject) -> JsonObject:
    """Spell the older keywords of one schema, not of the schemas inside it, the 2020-12 way."""
    tuple_items = isinstance(schema.get("items"), list) and "prefixItems" not in schema
    exclusive = {
        bound: schema[keyword]
        for keyword, bound in _DRAFT4_EXCLUSIVE_BOUNDS.items()
        if isinstance(schema.get(keyword), bool)
    }
    dependencies = schema.get("dependencies")
    split_dependencies = isinstance(dependencies, dict) and all(
        isinstance(schema.get(keyword, {}), dict) for keyword in _DEPENDENT_KEYWORDS
    )
    converted: JsonObject = {}
    for key, value in schema.items():
        if split_dependencies and key == "dependencies":
            continue
        if tuple_items and key == "items":
            converted["prefixItems"] = value
        elif tuple_items and key == "additionalItems":
            converted["items"] = value
        elif key in _DRAFT4_EXCLUSIVE_BOUNDS and isinstance(value, bool):
            bound = schema.get(_DRAFT4_EXCLUSIVE_BOUNDS[key])
            if value and _is_number(bound):
                converted[key] = bound
        elif exclusive.get(key) is True and _is_number(value):
            continue  # Its exclusive keyword carries the value now.
        else:
            converted[key] = value
    if split_dependencies:
        assert isinstance(dependencies, dict)
        for name, dependency in dependencies.items():
            keyword = "dependentRequired" if isinstance(dependency, list) else "dependentSchemas"
            converted.setdefault(keyword, {}).setdefault(name, dependency)
    return converted


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


@dataclass(frozen=True)
class ObjectFields:
    """The fields an object schema declares, merged with those of its branches."""

    properties: dict[str, Any]
    required: tuple[str, ...]
    # Whether a ``properties`` keyword declared them at all.
    declared: bool
    # Whether an explicit ``additionalProperties`` other than false, or
    # ``patternProperties``, accepts undeclared names.
    open: bool


def object_fields(schema: Mapping[str, Any], root: Any) -> ObjectFields | None:
    """Return the fields *schema* declares itself and through ``allOf`` and ``$ref``.

    Every branch of ``allOf`` and a reference beside the keywords apply to the
    same instance, so their properties and required names are the object's own;
    the first declaration of a name wins. A reference resolves inside *root*.
    ``None`` when a branch cannot be read (a reference to an anchor or outside
    the schema): the names it declares would be missing.
    """
    parts = _schema_parts(schema, root)
    if parts is None:
        return None
    fields: dict[str, Any] = {}
    required: dict[str, None] = {}
    declared = is_open = False
    for part in parts:
        properties = part.get("properties")
        if isinstance(properties, dict):
            declared = True
            for name, value in properties.items():
                fields.setdefault(name, value)
        listed = part.get("required")
        if isinstance(listed, list):
            required.update((name, None) for name in listed if isinstance(name, str))
        if part.get("additionalProperties", False) is not False or "patternProperties" in part:
            is_open = True
    return ObjectFields(fields, tuple(required), declared, is_open)


def _schema_parts(schema: Mapping[str, Any], root: Any) -> list[Mapping[str, Any]] | None:
    """Read each schema applying to the same value once, in declaration order."""
    parts: list[Mapping[str, Any]] = []
    pending: list[Any] = [schema]
    visited: set[int] = set()
    while pending:
        branch = pending.pop()
        if isinstance(branch, bool):
            continue
        if not isinstance(branch, Mapping):
            return None
        if id(branch) in visited:
            continue
        visited.add(id(branch))
        parts.append(branch)
        if "$ref" in branch:
            pending.append(_local_reference(branch["$ref"], root))
        branches = branch.get("allOf")
        if isinstance(branches, list):
            pending.extend(reversed(branches))
    return parts


def repair_shape(schema: JsonObject, root: JsonObject) -> JsonObject:
    """Collect conversion hints only. Validate candidates against the original schema.

    A sibling's properties do not replace the referenced ones. Where several
    declarations constrain one field, repair it against their conjunction.
    """
    if "$ref" not in schema and "allOf" not in schema:
        return schema
    parts = _schema_parts(schema, root)
    if parts is None:
        return schema
    shape = dict(schema)
    fields: dict[str, list[Any]] = {}
    for part in parts:
        for key in (
            "type",
            "items",
            "prefixItems",
            "additionalProperties",
            "patternProperties",
            "oneOf",
            "anyOf",
        ):
            if key in part:
                shape.setdefault(key, part[key])
        properties = part.get("properties")
        if isinstance(properties, dict):
            shape.setdefault("properties", {})
            for name, value in properties.items():
                fields.setdefault(name, []).append(value)
    if fields:
        shape["properties"] = {
            name: values[0] if len(values) == 1 else {"allOf": values}
            for name, values in fields.items()
        }
    return shape


def declared_parameters(schema: Any) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Return the root parameters *schema* declares (name -> schema) and its required names.

    Root ``allOf`` branches and a local ``$ref`` declare parameters like the
    root's own ``properties`` (``object_fields``); when one of them cannot be
    read, only the root's own declarations count.
    """
    if not isinstance(schema, Mapping):
        return {}, ()
    fields = object_fields(schema, schema)
    if fields is not None:
        return fields.properties, fields.required
    properties = schema.get("properties")
    listed = schema.get("required")
    return (
        dict(properties) if isinstance(properties, dict) else {},
        tuple(name for name in listed if isinstance(name, str)) if isinstance(listed, list) else (),
    )


def _local_reference(reference: Any, root: Any) -> Any:
    """Return the schema a ``#`` or ``#/...`` reference names inside *root*, else ``None``."""
    if reference == "#":
        return root
    if not isinstance(reference, str) or not reference.startswith("#/"):
        return None
    node = root
    for part in reference[2:].split("/"):
        key = unquote(part).replace("~1", "/").replace("~0", "~")
        if isinstance(node, Mapping) and key in node:
            node = node[key]
        elif isinstance(node, list) and key.isdigit() and int(key) < len(node):
            node = node[int(key)]
        else:
            return None
    return node
