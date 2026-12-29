"""How Tool contracts read JSON Schemas: keyword positions, older drafts, object fields."""

from __future__ import annotations

import copy
import re
from collections.abc import Callable, Iterator, Mapping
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
_OLDER_DIALECT = re.compile(r"https?://json-schema\.org/(?:draft-0[467]|draft/2019-09)/schema#?")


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

    A converted schema declaring an older draft must identify the new dialect
    too, or following a local reference can switch back to the original rules.
    A schema without these spellings comes back equal.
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
    converted = _current_dialect_keywords(converted)
    dialect = schema.get("$schema")
    if isinstance(dialect, str) and _OLDER_DIALECT.fullmatch(dialect) and converted != schema:
        converted["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    return converted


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


def object_fields(
    schema: Mapping[str, Any],
    root: Any,
    *,
    matches: Callable[[Any], bool] | None = None,
    supplied: Mapping[str, Any] | None = None,
) -> ObjectFields | None:
    """Collect parameter candidates, or just those of matching alternatives.

    Every branch of ``allOf`` and a reference beside the keywords apply to the
    same instance, so their properties and required names are the object's own;
    the first declaration of a name wins. Alternatives contribute names but
    never unconditional requirements. A reference resolves inside *root*.
    ``None`` when a branch cannot be read (a reference to an anchor or outside
    the schema): the names it declares would be missing.
    """
    parts = _schema_parts(schema, root)
    if parts is None:
        return None
    fields: dict[str, Any] = {}
    required: dict[str, None] = {}
    declared = is_open = False
    unconditional = len(parts)
    visited = {id(part) for part in parts}
    # Append below so common declarations take precedence over alternatives.
    for index, part in enumerate(parts):
        properties = part.get("properties")
        if isinstance(properties, dict):
            declared = True
            for name, value in properties.items():
                fields.setdefault(name, value)
        if part.get("additionalProperties", False) is not False:
            is_open = True
        if "patternProperties" in part:
            if index < unconditional:
                is_open = True
            else:
                # A pattern local to one alternative declares matching names,
                # not every other argument of the enclosing Tool.
                declared = True
                for name in supplied or ():
                    if name not in fields and (constraints := field_declarations(part, name)):
                        fields[name] = _conjunction(constraints)
        for branch in _conditional_branches(part, supplied, matches):
            if not isinstance(branch, Mapping) or id(branch) in visited:
                continue
            extra = _schema_parts(branch, root)
            if extra is None:
                return None
            for nested in extra:
                if id(nested) not in visited:
                    visited.add(id(nested))
                    parts.append(nested)
    for part in parts[:unconditional]:
        listed = part.get("required")
        if isinstance(listed, list):
            required.update((name, None) for name in listed if isinstance(name, str))
    for name in required:
        if name in fields:
            continue
        for part in parts:
            if matches_for_name := field_declarations(part, name):
                fields[name] = _conjunction(matches_for_name)
                break
    return ObjectFields(fields, tuple(required), declared, is_open)


def _conditional_branches(
    part: Mapping[str, Any],
    supplied: Mapping[str, Any] | None,
    matches: Callable[[Any], bool] | None,
) -> Iterator[Any]:
    """Preserve every candidate before validation, then admit only active declarations."""
    for keyword in ("anyOf", "oneOf"):
        for branch in part.get(keyword, ()):
            if matches is None or matches(branch):
                yield branch
    if "if" in part:
        if matches is None:
            yield part.get("then")
            yield part.get("else")
        else:
            yield part.get("then" if matches(part["if"]) else "else")
    for trigger, branch in part.get("dependentSchemas", {}).items():
        if matches is None or (supplied is not None and trigger in supplied):
            yield branch


def _schema_parts(schema: Mapping[str, Any], root: Any) -> list[Mapping[str, Any]] | None:
    """Read each schema applying to the same value once, in declaration order."""
    if "$ref" not in schema and "allOf" not in schema:
        return [schema]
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


def field_declarations(schema: Mapping[str, Any], key: str) -> list[Any]:
    """Return all explicit matches in one schema, before additionalProperties applies."""
    properties = schema.get("properties", {})
    matches = [properties[key]] if key in properties else []
    for pattern, constraint in schema.get("patternProperties", {}).items():
        if re.search(pattern, key):
            matches.append(constraint)
    return matches


def _conjunction(constraints: list[Any]) -> Any:
    if not constraints:
        return None
    return constraints[0] if len(constraints) == 1 else {"allOf": constraints}


class RepairShape:
    """Read conversion hints across conjuncts without replacing the schema used for validation."""

    def __init__(self, schema: JsonObject, root: JsonObject) -> None:
        self.schema = schema
        self.parts = _schema_parts(schema, root) or [schema]
        self.types: set[str] = set()
        for part in self.parts:
            declared = part.get("type")
            if isinstance(declared, str):
                self.types.add(declared)
            elif isinstance(declared, list):
                self.types.update(declared)
        if not self.types:
            if any("properties" in part for part in self.parts):
                self.types.add("object")
            if any("items" in part or "prefixItems" in part for part in self.parts):
                self.types.add("array")

    def alternatives(self) -> Iterator[Any]:
        for part in self.parts:
            for keyword in ("oneOf", "anyOf"):
                yield from part.get(keyword, ())

    def field(self, key: str) -> Any:
        constraints = []
        for part in self.parts:
            # A matching pattern excludes this part's additionalProperties,
            # even if the pattern places no restriction on the value.
            if matches := field_declarations(part, key):
                constraints.extend(matches)
            elif "additionalProperties" in part:
                constraints.append(part["additionalProperties"])
        return _conjunction(constraints)

    def item(self, index: int) -> Any:
        constraints = []
        for part in self.parts:
            prefix = part.get("prefixItems", ())
            if index < len(prefix):
                constraints.append(prefix[index])
            elif "items" in part:
                constraints.append(part["items"])
        return _conjunction(constraints)


def declared_parameters(schema: Any) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Return the root parameters *schema* declares (name -> schema) and its required names.

    Root alternatives, ``allOf`` branches and a local ``$ref`` declare parameters like the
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
