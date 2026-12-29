"""Canonical Tool schema compilation and runtime validation."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
from collections import OrderedDict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import TYPE_CHECKING, Any

from core.utils.json_schema import SCHEMA_MAPS, schema_error, validator_for_schema

if TYPE_CHECKING:
    from jsonschema import Draft202012Validator

from core.tools._argument_repair import (
    decode_json_argument,
    load_json_value,
    normalize_schema_value,
    same_json_value,
)
from core.tools._contract_error import ToolContractError
from core.tools._contract_fields import (
    _closed_root_parameters,
    _decisive,
    _label_value,
    _similar_names,
)
from core.tools._contract_validation import (
    CALL_NOTE_FIELD,
    _argument_problems,
    _format_path,
    _parameter_line,
    _render_argument_problems,
    _validate_result_data,
    ignored_fields_note,
)
from core.tools._schema_reading import (
    DATA_KEYWORDS,
    current_dialect_schema,
    declared_parameters,
    field_declarations,
    object_fields,
)
from core.tools.model_names import model_tool_name

JsonObject = dict[str, Any]

# A label some Models attach to a call; it requests nothing.
_REMARK = "commentary"
# The fields of a call sent as one name/value pair: {"name": "command", "value": "ls"}.
_PAIR_NAME = "name"
_PAIR_VALUE = "value"

_TOOL_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
# Compiled contracts keyed by the digest of their exact JSON inputs. Chat compiles
# every Provider Tool definition per request; the definitions rarely change.
_CONTRACT_CACHE_LIMIT = 512
_CONTRACT_CACHE: OrderedDict[str, ToolContract] = OrderedDict()
_CONTRACT_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True)
class ToolContract:
    """One compiled, Provider-neutral Tool contract."""

    name: str
    input_schema: JsonObject
    result_schema: JsonObject | None
    parallel_safe: bool
    schema_fingerprint: str
    _direct_parameters: frozenset[str] | None = None
    # Only the call-local copy retained for revalidation can carry this edit.
    _dispatch_note: tuple[str, bool, str | None] | None = field(
        default=None, repr=False, compare=False
    )

    @cached_property
    def input_validator(self) -> Draft202012Validator:
        return validator_for_schema(self.input_schema)

    @cached_property
    def result_validator(self) -> Draft202012Validator | None:
        return validator_for_schema(self.result_schema) if self.result_schema is not None else None

    def accepts_without_repair(self, arguments: Any) -> bool:
        """Recognize calls whose received JSON can go straight to the handler."""
        return (
            self._direct_parameters is not None
            and isinstance(arguments, dict)
            and arguments.keys() <= self._direct_parameters
            and not _has_float(arguments)
            and self.input_validator.is_valid(arguments)
        )

    def normalize_arguments(self, arguments: Any) -> Any:
        """Repair common unambiguous model encodings in a copied argument value.

        An empty value under a name that is not a parameter requests nothing,
        and neither does a label under ``commentary``, which some Models attach
        to calls to name their output channel; both are dropped instead of
        rejected. A ``commentary`` holding an object or text stays, so the call
        is refused rather than run without what it carries.
        """
        copied_arguments = copy.deepcopy(arguments)
        # Child repairs evolve this validator. Use its schema throughout so
        # an embedded resource cannot switch the validator back to stock.
        schema = self.input_validator.schema
        assert isinstance(schema, dict)
        normalized = normalize_schema_value(
            copied_arguments,
            schema,
            root_schema=schema,
            root_validator=self.input_validator,
        )
        parameters = _closed_root_parameters(self.input_schema, normalized)
        if parameters is None or not isinstance(normalized, dict):
            return normalized
        return {
            key: value
            for key, value in normalized.items()
            if key in parameters
            or (value not in (None, "", [], {}) and not (key == _REMARK and _label_value(value)))
        }

    def read_name_value_pair(self, arguments: Any, *, unadvertised: Collection[str] = ()) -> Any:
        """Read a call sent as one name/value pair as that parameter.

        ``{"name": "command", "value": "ls"}`` is ``{"command": "ls"}`` when
        neither ``name`` nor ``value`` is a parameter (advertised or in
        ``unadvertised``), ``name`` is exactly one of the advertised parameters,
        and every other field is another parameter, or the same one with the
        same value. Anything else stays as sent, for the owner's repair and
        validation.
        """
        call = arguments
        if isinstance(call, str):
            try:
                call = load_json_value(call)
            except ToolContractError:
                raise  # Never reinterpret a repeated key as a pair.
            except ValueError, RecursionError:
                return arguments
        if not isinstance(call, dict) or _PAIR_VALUE not in call:
            return arguments
        parameters = _closed_root_parameters(self.input_schema, call)
        if parameters is None:
            return arguments
        known = {*parameters, *unadvertised}
        field = call.get(_PAIR_NAME)
        if (
            not isinstance(field, str)
            or field not in parameters
            or {_PAIR_NAME, _PAIR_VALUE} & known
        ):
            return arguments
        value = call[_PAIR_VALUE]
        rest = {key: item for key, item in call.items() if key not in (_PAIR_NAME, _PAIR_VALUE)}
        if not rest.keys() - {_REMARK} <= known:
            return arguments
        if field in rest and not same_json_value(rest[field], value):
            return arguments
        return {**rest, field: value}

    def drop_inert_fields(
        self,
        arguments: Any,
        *,
        unadvertised: Mapping[str, JsonObject] | None = None,
        withheld: Collection[str] = (),
    ) -> tuple[Any, tuple[str, ...]]:
        """Return the arguments without unknown fields the call can run without.

        Also returns the dropped names, which the call's result names as without
        effect. An unknown field stays, and ``validate_arguments`` refuses the
        call, when ignoring it could change what the call does: its name is
        close to a parameter, so it is likely a misspelled one; it is one of
        ``withheld``, parameters of the Tool this Model request left out; it
        reads as a mode, condition or safety switch (``dryRun``, ``mode``,
        ``force``), or as a target or content of its own (``thread_id``,
        ``message``); or its value is content or fields of the call rather
        than a label (an object, or text with a line break or longer than a
        label).
        """
        parameters = _closed_root_parameters(self.input_schema, arguments)
        if parameters is None or not isinstance(arguments, dict):
            return arguments, ()
        known = {*parameters, *(unadvertised or {})}
        inert = tuple(
            key
            for key, value in arguments.items()
            if key not in known
            and key not in withheld
            and not _similar_names(key, list(known))
            and not _decisive(key)
            and _label_value(value)
        )
        if not inert:
            return arguments, ()
        kept = {key: value for key, value in arguments.items() if key not in inert}
        return kept, inert

    def validate_with_inert_fields(
        self,
        arguments: Any,
        *,
        unadvertised: Mapping[str, JsonObject] | None = None,
        withheld: Collection[str] = (),
        display_name: str | None = None,
    ) -> tuple[Any, tuple[str, ...]]:
        """Keep the ignored names for a successful result and all errors for a refused call."""
        kept, ignored = self.drop_inert_fields(
            arguments, unadvertised=unadvertised, withheld=withheld
        )
        try:
            self.validate_arguments(kept, unadvertised=unadvertised, display_name=display_name)
        except ToolContractError:
            if ignored:
                self.validate_arguments(
                    arguments, unadvertised=unadvertised, display_name=display_name
                )
            raise
        return kept, ignored

    def validate_arguments(
        self,
        arguments: Any,
        *,
        unadvertised: Mapping[str, JsonObject] | None = None,
        display_name: str | None = None,
    ) -> None:
        """Raise one readable error naming every argument problem, if any.

        ``unadvertised`` maps root parameters the Tool accepts without offering
        them to the Model to their schemas; they are validated but never listed.
        """
        problems, names_matter = _argument_problems(
            self.input_validator, arguments, unadvertised or {}
        )
        if problems:
            raise ToolContractError(
                _render_argument_problems(
                    display_name or model_tool_name(self.name),
                    self.input_schema,
                    problems,
                    names_matter,
                )
            )

    def no_arguments_message(self, *, display_name: str | None = None) -> str:
        """Return the refusal of a call that arrived with no arguments at all.

        Such a call lost its arguments on the way, most often in Tool-call
        markup the Provider could not read, so naming each missing parameter
        would miss the point: the whole call has to be sent again.
        """
        tool_name = display_name or model_tool_name(self.name)
        lines = [
            f"{tool_name} was not run: the call arrived with no arguments at all. "
            "Send the complete call again."
        ]
        parameter_line = _parameter_line(tool_name, self.input_schema)
        if parameter_line:
            lines.append(parameter_line)
        return "\n".join(lines)

    def for_annotated_result(self, original: JsonObject, annotated: JsonObject) -> ToolContract:
        """Remember the one edit made by dispatch, never on the cached contract."""
        if self.result_schema is None or not original["ok"] or original is annotated:
            return self
        data = original["data"]
        after = annotated["data"][CALL_NOTE_FIELD]
        return replace(
            self, _dispatch_note=(after, CALL_NOTE_FIELD in data, data.get(CALL_NOTE_FIELD))
        )

    def validate_success_data(self, data: Any) -> None:
        """Check the Tool's own data, even when Chat rechecks an annotated result."""
        validator = self.result_validator
        if validator is None:
            if not isinstance(data, dict):
                raise ToolContractError("data must be an object")
            return
        if self._dispatch_note is not None and isinstance(data, dict):
            annotated, present, original = self._dispatch_note
            if data.get(CALL_NOTE_FIELD) == annotated:
                data = dict(data)
                if present:
                    data[CALL_NOTE_FIELD] = original
                else:
                    del data[CALL_NOTE_FIELD]
        _validate_result_data(validator, data)


def compile_tool_contract(
    *,
    name: str,
    input_schema: JsonObject,
    result_schema: JsonObject | None = None,
    parallel_safe: bool = True,
    require_closed_input: bool = True,
) -> ToolContract:
    """Validate, copy, compile, and fingerprint one canonical Tool contract.

    Identical JSON inputs return the same immutable contract without validating
    the schemas again; any content change compiles afresh.
    """
    key = _contract_cache_key(
        name, input_schema, result_schema, parallel_safe, require_closed_input
    )
    if key is not None:
        with _CONTRACT_CACHE_LOCK:
            cached = _CONTRACT_CACHE.get(key)
            if cached is not None:
                _CONTRACT_CACHE.move_to_end(key)
                return cached
    contract = _compile_tool_contract(
        name=name,
        input_schema=input_schema,
        result_schema=result_schema,
        parallel_safe=parallel_safe,
        require_closed_input=require_closed_input,
    )
    if key is not None:
        with _CONTRACT_CACHE_LOCK:
            _CONTRACT_CACHE[key] = contract
            _CONTRACT_CACHE.move_to_end(key)
            while len(_CONTRACT_CACHE) > _CONTRACT_CACHE_LIMIT:
                _CONTRACT_CACHE.popitem(last=False)
    return contract


def _contract_cache_key(
    name: Any,
    input_schema: Any,
    result_schema: Any,
    parallel_safe: Any,
    require_closed_input: Any,
) -> str | None:
    """Digest plain JSON inputs; ``None`` leaves anything else to validation.

    Only exact JSON types qualify, so a value ``json.dumps`` would coerce (such
    as a tuple) can never share a contract with the JSON value it resembles.
    """
    if not (_is_plain_json(input_schema) and _is_plain_json(result_schema)):
        return None
    try:
        encoded = json.dumps(
            [name, input_schema, result_schema, parallel_safe, require_closed_input],
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    except TypeError, ValueError:
        return None
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _has_float(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_has_float(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_float(item) for item in value)
    return isinstance(value, float)


def _plain_repair_schema(node: Any) -> bool:
    """In these schemas every child that repair visits is already validated by its parent."""
    if isinstance(node, list):
        return all(_plain_repair_schema(item) for item in node)
    if not isinstance(node, dict):
        return True
    dynamic = {"$ref", "$schema", "patternProperties", "oneOf", "anyOf", "if", "dependentSchemas"}
    return not (dynamic & node.keys()) and all(_plain_repair_schema(item) for item in node.values())


def _is_plain_json(value: Any) -> bool:
    if isinstance(value, dict):
        return all(isinstance(key, str) and _is_plain_json(item) for key, item in value.items())
    if isinstance(value, list):
        return all(_is_plain_json(item) for item in value)
    return value is None or isinstance(value, (str, int, float))


def _compile_tool_contract(
    *,
    name: str,
    input_schema: JsonObject,
    result_schema: JsonObject | None,
    parallel_safe: bool,
    require_closed_input: bool,
) -> ToolContract:
    if not isinstance(name, str) or not name:
        raise ToolContractError("Tool name is required")
    if _TOOL_NAME_PATTERN.fullmatch(name) is None:
        raise ToolContractError(
            "Tool name must start with a letter and contain at most 64 letters, digits, "
            "or underscores"
        )
    if not isinstance(parallel_safe, bool):
        raise ToolContractError("Tool parallel_safe must be a boolean")

    canonical_input = _compile_schema(
        input_schema,
        label="input",
        require_closed_objects=require_closed_input,
    )
    canonical_result = (
        _compile_schema(result_schema, label="result", require_closed_objects=True)
        if result_schema is not None
        else None
    )
    fingerprint_payload = {
        "name": name,
        "input_schema": canonical_input,
        "result_schema": canonical_result,
        "parallel_safe": parallel_safe,
    }
    encoded = json.dumps(
        fingerprint_payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    parameters = _closed_root_parameters(canonical_input)
    return ToolContract(
        _direct_parameters=(
            frozenset(parameters)
            if parameters is not None and _plain_repair_schema(canonical_input)
            else None
        ),
        name=name,
        input_schema=canonical_input,
        result_schema=canonical_result,
        parallel_safe=parallel_safe,
        schema_fingerprint=hashlib.sha256(encoded).hexdigest(),
    )


def _compile_schema(
    schema: Any,
    *,
    label: str,
    require_closed_objects: bool,
) -> JsonObject:
    if not isinstance(schema, dict):
        raise ToolContractError(f"Tool {label} schema must be a JSON Schema object")
    canonical = copy.deepcopy(schema)
    if (error := schema_error(canonical)) is not None:
        path = _format_path(error.absolute_schema_path)
        raise ToolContractError(f"Tool {label} schema{path}: {error.message}") from None

    if canonical.get("type") != "object":
        raise ToolContractError(f"Tool {label} schema root must have type object")
    _validate_schema_invariants(
        canonical,
        root=canonical,
        label=label,
        path=(),
        require_closed_objects=require_closed_objects,
    )
    return canonical


def _validate_schema_invariants(
    node: Any,
    *,
    root: JsonObject,
    label: str,
    path: tuple[str | int, ...],
    require_closed_objects: bool,
    schema: bool = True,
) -> None:
    """Check every schema inside *node*; *schema* says whether *node* is one itself."""
    if isinstance(node, dict):
        if schema:
            _validate_schema_node(
                node,
                root=root,
                label=label,
                path=path,
                require_closed_objects=require_closed_objects,
            )
        for key, value in node.items():
            if schema and key in DATA_KEYWORDS:
                continue
            _validate_schema_invariants(
                value,
                root=root,
                label=label,
                path=(*path, key),
                require_closed_objects=require_closed_objects,
                schema=not (schema and key in SCHEMA_MAPS),
            )
    elif isinstance(node, list):
        for index, value in enumerate(node):
            _validate_schema_invariants(
                value,
                root=root,
                label=label,
                path=(*path, index),
                require_closed_objects=require_closed_objects,
            )


def _validate_schema_node(
    node: JsonObject,
    *,
    root: JsonObject,
    label: str,
    path: tuple[str | int, ...],
    require_closed_objects: bool,
) -> None:
    reference = node.get("$ref")
    # A fragment (``#``, ``#/$defs/...``, ``#anchor``) stays inside this schema.
    if isinstance(reference, str) and not reference.startswith("#"):
        raise ToolContractError(f"Tool {label} schema{_format_path(path)} uses an external $ref")
    if node.get("type") != "object" or "properties" not in node:
        return
    if require_closed_objects and node.get("additionalProperties") is not False:
        raise ToolContractError(
            f"Tool {label} schema{_format_path(path)} must set additionalProperties to false"
        )
    properties = node.get("properties")
    if not isinstance(properties, dict):
        raise ToolContractError(
            f"Tool {label} schema{_format_path(path)} properties must be an object"
        )
    required = node.get("required", [])
    if not isinstance(required, list):
        raise ToolContractError(
            f"Tool {label} schema{_format_path(path)} required must be an array"
        )
    declared: Collection[Any] = properties
    if node.get("additionalProperties") is not False:
        # The object accepts what its allOf branches and $ref declare; with
        # additionalProperties false it refuses every name outside its own.
        fields = object_fields(node, root)
        if fields is not None:
            declared = fields.properties
    unknown_required = sorted(
        name for name in required if name not in declared and not field_declarations(node, name)
    )
    if unknown_required:
        names = ", ".join(unknown_required)
        raise ToolContractError(
            f"Tool {label} schema{_format_path(path)} requires unknown properties: {names}"
        )


__all__ = [
    "CALL_NOTE_FIELD",
    "ToolContract",
    "ToolContractError",
    "compile_tool_contract",
    "current_dialect_schema",
    "declared_parameters",
    "decode_json_argument",
    "ignored_fields_note",
    "load_json_value",
]
