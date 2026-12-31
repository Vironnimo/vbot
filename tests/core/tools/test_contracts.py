"""Tools: canonical contract compilation, argument errors and argument repair."""

from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any

import pytest

from core.tools import (
    InvalidToolResultError,
    ToolContext,
    ToolContractError,
    ToolRegistry,
    compile_tool_contract,
    tool_failure,
    tool_success,
)
from core.tools.call_syntax import normalize_call_arguments
from core.tools.contracts import current_dialect_schema, declared_parameters
from tests.core.tools.tools_test_support import JsonObject, make_context


def _input_schema() -> JsonObject:
    return {
        "type": "object",
        "properties": {
            "count": {"type": "integer", "minimum": 1},
            "label": {"type": "string", "minLength": 1},
        },
        "required": ["count"],
        "additionalProperties": False,
    }


_IGNORED = '"transition" had no effect: sample has no such parameter.'


def _open_contract(properties: JsonObject, **schema: Any) -> Any:
    """A model-facing contract: root ``properties`` without ``additionalProperties``."""
    return compile_tool_contract(
        name="sample",
        input_schema={"type": "object", "properties": properties, **schema},
        require_closed_input=False,
    )


# --- Compilation ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "input_schema", "message"),
    [
        pytest.param(
            "sample",
            {"type": "object", "properties": {"value": {"type": "string"}}},
            "must set additionalProperties to false",
            id="open-object",
        ),
        pytest.param(
            "sample",
            {
                "type": "object",
                "properties": {"value": {"$ref": "https://example.test/schema.json"}},
                "additionalProperties": False,
            },
            r"external \$ref",
            id="external-reference",
        ),
        pytest.param(
            "sample",
            {
                "type": "object",
                # A parameter named like a data keyword is still a schema.
                "properties": {"default": {"$ref": "https://example.test/schema.json"}},
                "additionalProperties": False,
            },
            r"external \$ref",
            id="external-reference-in-a-parameter-named-default",
        ),
        *(
            pytest.param(
                "sample",
                {"type": "object", "properties": {"value": invalid}, "additionalProperties": False},
                "Tool input schema",
                id=case,
            )
            for case, invalid in (
                ("duplicate-type", {"type": ["string", "string"]}),
                ("duplicate-required", {"required": ["id", "id"]}),
                ("boolean-length", {"minLength": True}),
                ("invalid-pattern", {"pattern": "["}),
                ("invalid-nested-schema", {"items": {"enum": 42}}),
                ("invalid-fallback-keyword", {"dependentRequired": {"a": 42}}),
            )
        ),
        *(
            pytest.param(name, _input_schema(), "Tool name must start with a letter", id=name)
            for name in ("1tool", "tool-name", "tool name", "a" * 65)
        ),
    ],
)
def test_compile_rejects_an_unportable_contract(
    name: str, input_schema: JsonObject, message: str
) -> None:
    with pytest.raises(ToolContractError, match=message):
        compile_tool_contract(name=name, input_schema=input_schema)


def test_compile_leaves_schema_like_data_and_local_references_alone() -> None:
    # Data keywords hold instances, which no schema rule applies to; ``#`` is the
    # schema itself, so the definition recurses.
    like_a_schema = {
        "$schema": "saved-data",
        "type": "object",
        "properties": {},
        "required": ["status"],
    }
    external = {"$ref": "https://example.test/schema.json"}
    contract = _open_contract(
        {
            "filter": {"type": "object", "default": like_a_schema, "examples": [external]},
            "shape": {"const": like_a_schema},
            "choice": {"enum": [external, like_a_schema]},
            "$schema": {"type": "string"},
            "children": {"type": "array", "items": {"$ref": "#"}},
        }
    )

    contract.validate_arguments(
        {
            "children": [{"children": []}],
            "shape": like_a_schema,
            "choice": like_a_schema,
            "$schema": "name",
        }
    )
    with pytest.raises(ToolContractError):
        contract.validate_arguments({"children": [{"children": "none"}]})


def test_older_draft_spellings_read_as_their_2020_12_form() -> None:
    # MCP servers write Tool schemas for older drafts, whose tuple ``items`` and
    # boolean exclusive bounds 2020-12 refuses and whose ``dependencies`` it
    # ignores; data keywords stay as written.
    looks_older = {"items": ["a"], "additionalItems": False}
    query = {"type": "object", "default": looks_older, "examples": [looks_older]}
    older: JsonObject = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "properties": {
            "pair": {
                "type": "array",
                "items": [
                    {"type": "string"},
                    {"type": "integer", "minimum": 0, "exclusiveMinimum": True},
                ],
                "additionalItems": False,
            },
            "point": {"type": "array", "items": [{"type": "number"}]},
            "ratio": {"type": "number", "maximum": 1, "exclusiveMaximum": False},
            "query": query,
            "next": {"$ref": "#"},
        },
        "definitions": {"tuple": {"items": [{"type": "string"}]}},
        "dependencies": {"pair": ["ratio"], "point": {"required": ["pair"]}},
    }

    converted = current_dialect_schema(older)

    assert converted["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert converted["properties"] == {
        "pair": {
            "type": "array",
            "prefixItems": [{"type": "string"}, {"type": "integer", "exclusiveMinimum": 0}],
            "items": False,
        },
        "point": {"type": "array", "prefixItems": [{"type": "number"}]},
        "ratio": {"type": "number", "maximum": 1},
        "query": query,
        "next": {"$ref": "#"},
    }
    assert converted["definitions"] == {"tuple": {"prefixItems": [{"type": "string"}]}}
    assert "dependencies" not in converted
    assert converted["dependentRequired"] == {"pair": ["ratio"]}
    assert converted["dependentSchemas"] == {"point": {"required": ["pair"]}}
    assert current_dialect_schema(converted) == converted
    contract = compile_tool_contract(
        name="sample", input_schema=converted, require_closed_input=False
    )
    contract.validate_arguments({"pair": ["a", 1], "point": [1.5, "free"], "ratio": 1})
    contract.validate_arguments({"next": {"pair": ["a", 1], "ratio": 1}})
    for wrong in (
        {"pair": ["a", 0], "ratio": 1},
        {"pair": ["a", 1, "more"], "ratio": 1},
        {"next": {"pair": ["a", 1, "more"], "ratio": 1}},
        {"pair": ["a", 1]},
        {"point": [1.5]},
    ):
        with pytest.raises(ToolContractError):
            contract.validate_arguments(wrong)


@pytest.mark.parametrize(
    ("dialect", "ref_only"),
    [
        ("draft-04", True),
        ("draft-06", True),
        ("draft-07", True),
        ("draft/2019-09", False),
        ("draft/2020-12", False),
    ],
)
def test_reference_siblings_follow_the_declared_source_dialect(
    dialect: str, ref_only: bool
) -> None:
    reference = {"$ref": "#/definitions/name"}
    source: JsonObject = {
        "$schema": f"http://json-schema.org/{dialect}/schema#",
        "type": "object",
        "definitions": {"name": {"type": "string", "minLength": 1}},
        "properties": {
            "name": {**reference, "minLength": 5},
            "combined": {"allOf": [reference], "minLength": 5},
        },
    }
    converted = current_dialect_schema(source)
    contract = compile_tool_contract(
        name="sample", input_schema=converted, require_closed_input=False
    )
    assert converted["properties"]["name"] == (
        reference if ref_only else source["properties"]["name"]
    )
    assert contract.input_validator.is_valid({"name": "Ost"}) is ref_only
    assert not contract.input_validator.is_valid({"name": ""})
    assert not contract.input_validator.is_valid({"combined": "Ost"})
    contract.validate_arguments({"name": "Westhafen", "combined": "Westhafen"})


def test_conversion_refuses_to_drop_a_reference_target_in_an_embedded_schema() -> None:
    embedded = {
        "$id": "urn:example:record",
        "$schema": "http://json-schema.org/draft-07/schema#",
        "definitions": {"text": {"type": "string"}},
        "properties": {
            "wrapper": {"$ref": "#/definitions/text", "properties": {"name": {"type": "number"}}},
            "name": {"$ref": "#/properties/wrapper/properties/name"},
        },
    }
    with pytest.raises(ToolContractError, match="target would be lost"):
        current_dialect_schema({"type": "object", "properties": {"record": embedded}})


@pytest.mark.parametrize(
    ("schema", "parameters"),
    [
        pytest.param({"properties": {"value": {"type": "string"}}}, "value", id="properties"),
        pytest.param(
            {
                "allOf": [
                    {"properties": {"value": {"type": "string"}}, "required": ["value"]},
                    {"properties": {"mode": {"type": "string"}}},
                ]
            },
            "value (required), mode",
            id="root-composed-by-all-of",
        ),
        pytest.param(
            {
                "$ref": "#/$defs/base",
                "properties": {"mode": {"type": "string"}},
                "required": ["value"],
                "$defs": {"base": {"properties": {"value": {"type": "string"}}}},
            },
            "mode, value (required)",
            id="required-name-declared-by-a-ref",
        ),
    ],
)
def test_model_facing_object_compiles_open_but_its_properties_are_the_parameter_list(
    schema: JsonObject, parameters: str
) -> None:
    contract = compile_tool_contract(
        name="sample", input_schema={"type": "object", **schema}, require_closed_input=False
    )

    contract.validate_arguments({"value": "ok"})
    with pytest.raises(ToolContractError) as exc_info:
        contract.validate_arguments({"value": "ok", "extra": True})

    assert str(exc_info.value) == (
        f'sample was not run:\n- "extra" is not a parameter.\nsample parameters: {parameters}.'
    )


@pytest.mark.parametrize(
    "open_keywords",
    [
        {"additionalProperties": True},
        {"patternProperties": {"^x_": {"type": "string"}}},
        pytest.param({"allOf": [{"additionalProperties": True}]}, id="open-all-of-branch"),
    ],
)
def test_explicitly_open_root_accepts_and_keeps_unknown_arguments(
    open_keywords: JsonObject,
) -> None:
    contract = _open_contract({"value": {"type": "string"}}, **open_keywords)
    arguments = {"value": "ok", "x_extra": "kept", "x_empty": ""}

    normalized = contract.normalize_arguments(arguments)

    assert normalized == arguments
    contract.validate_arguments(normalized)


def test_fingerprint_is_deterministic_and_covers_result_and_scheduling_contracts() -> None:
    base = compile_tool_contract(
        name="sample",
        input_schema=_input_schema(),
        result_schema={"type": "object", "required": ["value"]},
    )
    reordered = compile_tool_contract(
        name="sample",
        input_schema={
            "additionalProperties": False,
            "required": ["count"],
            "properties": {
                "label": {"minLength": 1, "type": "string"},
                "count": {"minimum": 1, "type": "integer"},
            },
            "type": "object",
        },
        result_schema={"required": ["value"], "type": "object"},
    )
    changed_result = compile_tool_contract(
        name="sample",
        input_schema=_input_schema(),
        result_schema={"type": "object", "required": ["other"]},
    )
    serial = compile_tool_contract(
        name="sample",
        input_schema=_input_schema(),
        result_schema={"type": "object", "required": ["value"]},
        parallel_safe=False,
    )

    assert base.schema_fingerprint == reordered.schema_fingerprint
    assert changed_result.schema_fingerprint != base.schema_fingerprint
    assert serial.schema_fingerprint != base.schema_fingerprint


def test_identical_inputs_reuse_one_contract_until_their_content_changes() -> None:
    schema = _input_schema()
    first = compile_tool_contract(name="sample", input_schema=schema)

    again = compile_tool_contract(name="sample", input_schema=_input_schema())
    open_variant = compile_tool_contract(
        name="sample", input_schema=_input_schema(), require_closed_input=False
    )
    schema["properties"]["count"]["minimum"] = 5
    changed = compile_tool_contract(name="sample", input_schema=schema)

    # Equal content shares one contract; any input change compiles afresh.
    assert again is first
    assert open_variant is not first
    assert changed is not first
    assert first.input_schema["properties"]["count"]["minimum"] == 1
    first.validate_arguments({"count": 1})
    with pytest.raises(ToolContractError, match='"count" must be at least 5; received 1'):
        changed.validate_arguments({"count": 1})


def test_a_tuple_schema_stays_rejected_after_its_json_twin_compiled() -> None:
    compile_tool_contract(name="sample", input_schema=_input_schema())

    with pytest.raises(ToolContractError, match="is not of type 'array'"):
        compile_tool_contract(
            name="sample", input_schema={**_input_schema(), "required": ("count",)}
        )


# --- Argument errors --------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (
            {"label": "x"},
            'sample was not run:\n- "count" is required.\n'
            "sample parameters: count (required), label.",
        ),
        ({"count": "1.5"}, 'sample was not run: "count" must be an integer; received "1.5".'),
        ({"count": "abc"}, 'sample was not run: "count" must be an integer; received "abc".'),
        (
            {"count": "1e1000"},
            'sample was not run: "count" must be an integer; received "1e1000".',
        ),
        ({"count": "0"}, 'sample was not run: "count" must be at least 1; received 0.'),
        # Unknown fields the call cannot run without: a likely misspelled parameter, a
        # mode or safety switch, a target or a content of its own.
        (
            {"count": "2", "labels": "x"},
            'sample was not run:\n- "labels" is not a parameter. Did you mean "label"?\n'
            "sample parameters: count (required), label.",
        ),
        (
            {"count": "2", "dryRun": True},
            'sample was not run:\n- "dryRun" is not a parameter.\n'
            "sample parameters: count (required), label.",
        ),
        (
            {"count": "2", "thread_id": "42", "message": "Hi"},
            'sample was not run:\n- "thread_id" is not a parameter.\n'
            '- "message" is not a parameter.\nsample parameters: count (required), label.',
        ),
        *[
            ({"count": "2", field: "important extra content"}, {field})
            for field in ("subject", "title", "caption", "description", "heading", "summary")
        ],
        # Content or call fields under any name: text with a line break, an object.
        (
            {"count": "2", "retext": "## Correction\nThe parser stays."},
            'sample was not run:\n- "retext" is not a parameter.\n'
            "sample parameters: count (required), label.",
        ),
        (
            {"count": "2", "parameters": {"label": "x"}},
            'sample was not run:\n- "parameters" is not a parameter.\n'
            "sample parameters: count (required), label.",
        ),
        # A refused call names its other unknown fields too; commentary requests nothing.
        (
            {"label": "x", "mood": "calm", "commentary": "analysis"},
            'sample was not run:\n- "mood" is not a parameter.\n- "count" is required.\n'
            "sample parameters: count (required), label.",
        ),
    ],
)
async def test_dispatch_rejects_invalid_arguments_before_handler(
    arguments: JsonObject,
    message: str | set[str],
) -> None:
    calls = 0

    def handler(_context: ToolContext, _arguments: JsonObject) -> JsonObject:
        nonlocal calls
        calls += 1
        return tool_success({"value": "ok"})

    registry = ToolRegistry()
    registry.register("sample", "Sample.", _input_schema(), handler)

    with pytest.raises(ToolContractError) as exc_info:
        await registry.dispatch(make_context("sample"), arguments, ["sample"])

    if isinstance(message, set):
        assert all(f'"{field}"' in str(exc_info.value) for field in message)
    else:
        assert str(exc_info.value) == message
    assert calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dialect",
    ["https://json-schema.org/draft/2020-12/schema#", "http://json-schema.org/draft-07/schema#"],
)
async def test_dispatch_checks_decimal_steps_exactly_on_both_sides_of_the_handler(
    dialect: str,
) -> None:
    schema = {
        "$schema": dialect,
        "type": "object",
        "properties": {
            "length": {"type": "number", "multipleOf": 0.1},
            "width": {
                "$id": "https://example.test/width",
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "number",
                "multipleOf": 0.1,
            },
            "next": {"$ref": "#"},
        },
        "required": ["length"],
        "additionalProperties": False,
    }
    received: list[JsonObject] = []
    measurement: JsonObject = {"length": -0.7, "next": {"length": 1.2}}

    def handler(_context: ToolContext, arguments: JsonObject) -> JsonObject:
        received.append(arguments)
        return tool_success(measurement)

    registry = ToolRegistry()
    registry.register("sample", "Sample.", schema, handler, result_schema=schema)

    async def call(length: float) -> JsonObject:
        return await registry.dispatch(
            make_context("sample"), {"length": length, "width": "0.3"}, ["sample"]
        )

    assert await call(0.3) == tool_success({"length": -0.7, "next": {"length": 1.2}})
    with pytest.raises(ToolContractError):
        await call(0.30000000000000004)
    measurement["length"] = 0.31
    with pytest.raises(InvalidToolResultError):
        await call(0.2)
    assert received == [{"length": 0.3, "width": 0.3}, {"length": 0.2, "width": 0.3}]
    assert registry.get("sample").contract.input_schema == schema


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["inline", "allOf", "$ref"])
@pytest.mark.parametrize("required", [True, False])
async def test_result_notes_obey_the_complete_schema(shape: str, required: bool) -> None:
    fields: JsonObject = {
        "type": "object",
        "properties": {"note": {"type": "string", "maxLength": 7}},
        "required": ["note"] if required else [],
        "additionalProperties": False,
    }
    schema = {
        "inline": fields,
        "allOf": {"type": "object", "allOf": [fields]},
        "$ref": {"type": "object", "$ref": "#/$defs/doc", "$defs": {"doc": fields}},
    }[shape]
    registry = ToolRegistry()
    payload: JsonObject = {}
    registry.register(
        "sample",
        "Sample.",
        _input_schema(),
        lambda _c, _a: tool_success(payload),
        result_schema=schema,
    )

    async def call() -> JsonObject:
        return await registry.dispatch(make_context("sample"), {"count": 1}, ["sample"])

    if required:
        with pytest.raises(InvalidToolResultError):
            await call()
    else:
        assert await call() == tool_success({})
    for note in ("Meeting", ""):
        payload["note"] = note
        assert await call() == tool_success({"note": note})
    context = make_context("sample")
    annotated = await registry.dispatch(context, {"count": 1, "transition": "test"}, ["sample"])
    assert annotated["data"]["note"] == _IGNORED
    assert (
        registry.validate_result("sample", annotated, contract=context.result_contract) == annotated
    )
    # A hook that changes the note must still meet the actual field constraint.
    with pytest.raises(InvalidToolResultError):
        registry.validate_result(
            "sample", tool_success({"note": "too long"}), contract=context.result_contract
        )
    for invalid in (123, "too long"):
        payload["note"] = invalid
        with pytest.raises(InvalidToolResultError):
            await call()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        pytest.param(
            tool_success({"value": "ok"}),
            tool_success({"value": "ok", "note": _IGNORED}),
            id="success",
        ),
        pytest.param(
            tool_success({"value": "ok", "note": "Read as a list."}),
            tool_success({"value": "ok", "note": f"{_IGNORED} Read as a list."}),
            id="success-with-a-note",
        ),
        pytest.param(
            tool_failure("not_found", "No such item."),
            tool_failure("not_found", f"No such item.\n{_IGNORED}"),
            id="failure",
        ),
        pytest.param(
            ToolContractError("sample was not run: the label is taken."),
            ToolContractError(f"sample was not run: the label is taken.\n{_IGNORED}"),
            id="refusal",
        ),
    ],
)
async def test_an_unknown_field_without_effect_is_left_out_and_the_result_says_so(
    outcome: Any, expected: Any
) -> None:
    received: list[JsonObject] = []

    def handler(_context: ToolContext, arguments: JsonObject) -> JsonObject:
        received.append(arguments)
        if isinstance(outcome, Exception):
            raise outcome
        return dict(outcome)

    registry = ToolRegistry()
    # A closed result schema still admits the note.
    result_schema = {
        "type": "object",
        "properties": {"value": {"type": "string"}},
        "additionalProperties": False,
    }
    if isinstance(outcome, dict) and outcome.get("data") == {"value": "ok"}:
        result_schema["maxProperties"] = 1
    registry.register("sample", "Sample.", _input_schema(), handler, result_schema=result_schema)
    arguments = {"count": 2, "transition": "support wiring", "commentary": "analysis"}

    if isinstance(expected, Exception):
        with pytest.raises(ToolContractError) as exc_info:
            await registry.dispatch(make_context("sample"), arguments, ["sample"])
        assert str(exc_info.value) == str(expected)
    else:
        context = make_context("sample")
        result = await registry.dispatch(context, arguments, ["sample"])
        assert result == expected
        assert (
            registry.validate_result("sample", result, contract=context.result_contract) == expected
        )
    assert received == [{"count": 2}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(_input_schema(), id="direct"),
        pytest.param({"type": "object", "allOf": [_input_schema()]}, id="all-of"),
        pytest.param(
            {"type": "object", "$ref": "#/$defs/base", "$defs": {"base": _input_schema()}},
            id="reference",
        ),
    ],
)
async def test_a_parameter_the_model_request_left_out_is_never_ignored(schema: JsonObject) -> None:
    registry = ToolRegistry()
    registry.register("sample", "Sample.", schema, lambda _c, _a: pytest.fail("unexpected call"))
    offered = _open_contract({"count": {"type": "integer"}}, required=["count"])
    context = replace(make_context("sample"), input_contract=offered)

    with pytest.raises(ToolContractError):
        await registry.dispatch(context, {"count": 2, "label": "x"}, ["sample"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "arrived_empty"),
    [
        pytest.param({}, True, id="no-arguments"),
        # The owner's repair empties the call, but the Model did send arguments.
        pytest.param({"label": ""}, False, id="emptied-by-repair"),
    ],
)
async def test_a_call_that_arrived_without_arguments_is_asked_for_again_complete(
    arguments: JsonObject, arrived_empty: bool
) -> None:
    registry = ToolRegistry()
    registry.register(
        "sample",
        "Sample.",
        _input_schema(),
        lambda _context, _arguments: tool_success({"value": "ok"}),
        argument_normalizer=lambda call: {key: value for key, value in call.items() if value},
    )

    with pytest.raises(ToolContractError) as exc_info:
        await registry.dispatch(make_context("sample"), arguments, ["sample"])

    no_arguments = registry.get("sample").contract.no_arguments_message()
    assert (str(exc_info.value) == no_arguments) is arrived_empty
    assert "count" in str(exc_info.value)


@pytest.mark.asyncio
async def test_unadvertised_parameters_are_accepted_and_validated_but_never_offered() -> None:
    received: list[JsonObject] = []

    def handler(_context: ToolContext, arguments: JsonObject) -> JsonObject:
        received.append(arguments)
        return tool_success({"value": "ok"})

    registry = ToolRegistry()
    registry.register(
        "sample",
        "Sample.",
        {"type": "object", "properties": {"count": {"type": "integer"}}, "required": ["count"]},
        handler,
        open_input_schema=True,
        unadvertised_parameters={"legacy": {"type": "string", "enum": ["raw"]}},
    )

    await registry.dispatch(make_context("sample"), {"count": 1, "legacy": "raw"})
    with pytest.raises(ToolContractError) as exc_info:
        await registry.dispatch(make_context("sample"), {"legacy": "other"})

    assert received == [{"count": 1, "legacy": "raw"}]
    assert "legacy" not in registry.provider_definitions()[0]["parameters"]["properties"]
    assert str(exc_info.value) == (
        "sample was not run:\n"
        '- "count" is required.\n'
        '- "legacy" must be one of "raw"; received "other".\n'
        "sample parameters: count (required)."
    )


def test_argument_error_names_every_problem_with_a_suggestion_and_the_parameters() -> None:
    contract = compile_tool_contract(
        name="read",
        input_schema={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to the file to read (relative to the working "
                    "directory, or absolute). Line ranges use offset and limit.",
                },
                "offset": {"type": "integer"},
                "limit": {"type": "integer", "minimum": 1},
                "mode": {
                    "type": "string",
                    "enum": ["text", "bytes"],
                    "description": "text reads decoded lines; bytes reads raw bytes.",
                },
            },
            "required": ["path", "mode"],
        },
        require_closed_input=False,
    )

    with pytest.raises(ToolContractError) as exc_info:
        contract.validate_arguments({"file_path": "notes.txt", "limit": 0})

    assert str(exc_info.value) == (
        "read was not run:\n"
        '- "file_path" is not a parameter. Did you mean "path"?\n'
        '- "limit" must be at least 1; received 0.\n'
        '- "path" is required: Path to the file to read (relative to the working '
        "directory, or absolute).\n"
        '- "mode" is required: one of "text", "bytes".\n'
        "read parameters: path (required), offset, limit, mode (required)."
    )


@pytest.mark.parametrize(
    ("unknown", "hint"),
    [
        ("limti", ' Did you mean "limit"?'),
        ("counts", ' Did you mean "count"?'),
        ("max_count", ' Did you mean "count"?'),
        ("country", ""),
    ],
)
def test_unknown_parameter_hint_suggests_only_a_likely_misspelling(unknown: str, hint: str) -> None:
    contract = _open_contract({"query": {"type": "string"}, "count": {}, "limit": {}})

    with pytest.raises(ToolContractError) as exc_info:
        contract.validate_arguments({"query": "news", unknown: "x"})

    assert str(exc_info.value).splitlines()[1] == f'- "{unknown}" is not a parameter.{hint}'


@pytest.mark.parametrize(
    ("given", "hint"),
    [
        ("left_clik", ' Did you mean "left_click"?'),
        ("Left_Clik", ' Did you mean "left_click"?'),
        ("focus_window", ' Did you mean "focus"?'),
        ("other", ""),
    ],
)
def test_enum_error_suggests_only_a_likely_option(given: str, hint: str) -> None:
    contract = _open_contract(
        {"action": {"type": "string", "enum": ["left_click", "focus", "screenshot"]}}
    )

    with pytest.raises(ToolContractError) as exc_info:
        contract.validate_arguments({"action": given})

    assert str(exc_info.value) == (
        'sample was not run: "action" must be one of "left_click", "focus", "screenshot"; '
        f'received "{given}".{hint}'
    )


def test_nested_argument_problems_name_the_field_by_its_path() -> None:
    contract = compile_tool_contract(
        name="edit",
        input_schema={
            "type": "object",
            "properties": {
                "edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"old_text": {"type": "string", "minLength": 1}},
                        "required": ["old_text"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["edits"],
            "additionalProperties": False,
        },
    )

    with pytest.raises(ToolContractError) as exc_info:
        contract.validate_arguments({"edits": [{"old_text": ""}, {"old_text": "a", "new": "b"}]})

    assert str(exc_info.value) == (
        "edit was not run:\n"
        '- "edits[0].old_text" must not be empty.\n'
        '- "edits[1].new" is not a known field of "edits[1]".'
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("programmatic", [False, True])
async def test_literal_field_names_do_not_hide_nested_failures(programmatic: bool) -> None:
    value = {"type": "string", "minLength": 1}
    schema = {
        "type": "object",
        "properties": {
            "weights[0]": value,
            "weights": {"type": "array", "items": value},
            "a.b~/c": value,
            "a": {"type": "object", "properties": {"b~/c": value}, "additionalProperties": False},
        },
        "additionalProperties": False,
    }
    received: list[JsonObject] = []

    def handler(_context: ToolContext, arguments: JsonObject) -> JsonObject:
        received.append(arguments)
        return tool_success(arguments)

    registry = ToolRegistry()
    registry.register("sample", "Sample.", schema, handler, result_schema=schema)
    context = replace(make_context("sample"), programmatic=programmatic)
    arguments: JsonObject = {"weights[0]": "", "weights": [""], "a.b~/c": "", "a": {"b~/c": ""}}
    with pytest.raises(ToolContractError) as both:
        await registry.dispatch(context, arguments, ["sample"])
    arguments.update({"weights[0]": "ok", "a.b~/c": "ok"})
    with pytest.raises(ToolContractError) as nested:
        await registry.dispatch(context, arguments, ["sample"])
    for field in ('arguments["weights[0]"]', 'arguments["a.b~/c"]'):
        assert field in str(both.value) and field not in str(nested.value)
    for field in ('"weights[0]"', 'arguments.a["b~/c"]'):
        assert field in str(both.value) and field in str(nested.value)
    arguments.update({"weights": ["ok"], "a": {"b~/c": "ok"}})
    await registry.dispatch(context, arguments, ["sample"])
    assert received == [arguments]

    contract = compile_tool_contract(name="sample", input_schema=schema, result_schema=schema)
    for data, pointer in (
        ({"weights[0]": ""}, "/weights[0]"),
        ({"weights": [""]}, "/weights/0"),
        ({"a": {"b~/c": ""}}, "/a/b~0~1c"),
    ):
        with pytest.raises(ToolContractError) as result:
            contract.validate_success_data(data)
        assert str(result.value).startswith(f"data{pointer}:")


@pytest.mark.parametrize(
    ("required", "value", "message"),
    [
        pytest.param(
            [],
            "false",
            'sample was not run: "enabled" must be a boolean; received "false"; '
            "omit this optional field to use its default true.",
            id="optional-default",
        ),
        pytest.param(
            ["enabled"],
            "true",
            'sample was not run: "enabled" must be a boolean; received "true".',
            id="required-default",
        ),
    ],
)
def test_type_error_recommends_omitting_only_an_optional_default(
    required: list[str], value: str, message: str
) -> None:
    contract = compile_tool_contract(
        name="sample",
        input_schema={
            "type": "object",
            "properties": {"enabled": {"type": "boolean", "default": True}},
            "required": required,
            "additionalProperties": False,
        },
    )

    with pytest.raises(ToolContractError) as exc_info:
        contract.validate_arguments({"enabled": value})

    assert str(exc_info.value) == message


# --- Shared argument repair -------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_normalizes_unambiguous_model_encodings_without_mutating_call() -> None:
    received: JsonObject | None = None

    def handler(_context: ToolContext, arguments: JsonObject) -> JsonObject:
        nonlocal received
        received = arguments
        return tool_success({"value": "ok"})

    schema: JsonObject = {
        "type": "object",
        "properties": {
            "count": {"type": "integer", "minimum": 1},
            "ratio": {"type": "number"},
            "enabled": {"type": "boolean"},
            "items": {"type": "array", "items": {"type": "integer"}},
            "config": {
                "type": "object",
                "properties": {"retries": {"type": "integer"}},
                "required": ["retries"],
                "additionalProperties": False,
            },
            "optional": {"type": ["object", "null"]},
        },
        "required": ["count", "ratio", "enabled", "items", "config", "optional"],
        "additionalProperties": False,
    }
    registry = ToolRegistry()
    registry.register("sample", "Sample.", schema, handler)
    original = {
        "count": "72",
        "ratio": "0.7",
        "enabled": " TRUE ",
        "items": '["1", "2"]',
        "config": '{"retries":"3"}',
        "optional": "null",
    }
    call = {**original}

    result = await registry.dispatch(make_context("sample"), call, ["sample"])

    assert result == tool_success({"value": "ok"})
    assert received == {
        "count": 72,
        "ratio": 0.7,
        "enabled": True,
        "items": [1, 2],
        "config": {"retries": 3},
        "optional": None,
    }
    assert call == original


@pytest.mark.asyncio
async def test_required_parameter_can_be_declared_by_a_pattern() -> None:
    registry = ToolRegistry()
    schema = {
        "type": "object",
        "properties": {},
        "patternProperties": {"^tag_": {"type": "string"}},
        "required": ["tag_blue"],
        "additionalProperties": False,
    }
    received: list[JsonObject] = []

    def handler(_context: ToolContext, arguments: JsonObject) -> JsonObject:
        received.append(arguments)
        return tool_success({})

    with pytest.raises(ToolContractError):
        registry.register("sample", "Sample.", {**schema, "required": ["other"]}, handler)
    registry.register("sample", "Sample.", schema, handler)
    await registry.dispatch(make_context("sample"), {"tag_blue": "A"}, ["sample"])
    for invalid in ({"tag_red": "A"}, {"tag_blue": [1]}, {"tag_blue": "A", "other": "B"}):
        with pytest.raises(ToolContractError):
            await registry.dispatch(make_context("sample"), invalid, ["sample"])
    assert received == [{"tag_blue": "A"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("union", ["anyOf", "oneOf", "if"])
@pytest.mark.parametrize("explicit_closure", [True, False])
async def test_dispatch_accepts_only_the_selected_operations_fields(
    union: str, explicit_closure: bool
) -> None:
    registry = ToolRegistry()
    received: list[JsonObject] = []

    def handler(_context: ToolContext, arguments: JsonObject) -> JsonObject:
        received.append(arguments)
        return tool_success({})

    schema: JsonObject = {
        "type": "object",
        "properties": {"operation": {"type": "string"}},
        "required": ["operation"],
        union: [
            {
                "properties": {"operation": {"const": op}, f"{op}_code": {"type": "string"}},
                "patternProperties": {f"^{op}_tag_": {"type": "string"}},
                "required": [f"{op}_code"],
            }
            for op in ("room", "section")
        ],
    }
    if union == "if":
        schema["then"], schema["else"] = schema["if"]
        schema["if"] = {"properties": {"operation": {"const": "room"}}}
    if explicit_closure:
        schema["unevaluatedProperties"] = False
    registry.register("sample", "Sample.", schema, handler, open_input_schema=True)
    names, required = declared_parameters(schema)
    assert set(names) == {"operation", "room_code", "section_code"}
    assert required == ("operation",)
    valid: list[JsonObject] = [
        {"operation": "room", "room_code": "A", "room_tag_blue": ""},
        {"operation": "section", "section_code": "B", "section_tag_large": "yes"},
    ]
    for args in valid:
        await registry.dispatch(make_context("sample"), args, ["sample"])
    for args in (
        {"operation": "room"},
        valid[0] | {"section_code": "B"},
        valid[0] | {"section_tag_large": "yes"},
        valid[0] | {"dry_run": True},
        valid[1] | {"room_code": "A"},
    ):
        with pytest.raises(ToolContractError):
            await registry.dispatch(make_context("sample"), args, ["sample"])
    assert received == valid


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["if", "dependentSchemas"])
async def test_dispatch_keeps_an_optional_filter_only_for_its_trigger(condition: str) -> None:
    registry = ToolRegistry()
    received: list[JsonObject] = []

    def handler(_context: ToolContext, arguments: JsonObject) -> JsonObject:
        received.append(arguments)
        return tool_success({})

    zone = {"properties": {"zone": {"type": "string"}}}
    schema: JsonObject = {
        "type": "object",
        "properties": {"inventory": {"type": "string"}},
    }
    unfiltered = {"inventory": "shelves"}
    if condition == "if":
        # With label missing the predicate succeeds. Removing "summary"
        # would activate a filter that was invalid on the received call.
        schema["if"] = {"properties": {"label": {"const": "details"}}, "additionalProperties": True}
        schema["then"] = zone
        unfiltered["label"] = "summary"
    else:
        schema["dependentSchemas"] = {"label": zone}
    registry.register("sample", "Sample.", schema, handler, open_input_schema=True)
    filtered = {"inventory": "shelves", "label": "details", "zone": "North"}
    await registry.dispatch(make_context("sample"), filtered, ["sample"])
    await registry.dispatch(make_context("sample"), unfiltered, ["sample"])
    with pytest.raises(ToolContractError):
        await registry.dispatch(make_context("sample"), unfiltered | {"zone": "North"}, ["sample"])
    assert received == [filtered, unfiltered]


@pytest.mark.asyncio
async def test_dispatch_repairs_referenced_and_sibling_fields_together() -> None:
    registry = ToolRegistry()
    received: list[JsonObject] = []

    def handler(_context: ToolContext, arguments: JsonObject) -> JsonObject:
        received.append(arguments)
        return tool_success({})

    choice = {"type": ["boolean", "integer"]}
    allowed = {"enum": [True, False, 0]}
    base = {
        "properties": {
            "count": {"type": "integer", "minimum": 2},
            "choice": choice,
            "choices": {"type": "array", "items": choice},
        },
    }
    schema = {
        "type": "object",
        "$defs": {"base": {"allOf": [base]}},
        "$ref": "#/$defs/base",
        "properties": {
            "enabled": {"type": "boolean"},
            "choice": allowed,
            "choices": {"type": "array", "items": allowed},
        },
        "required": ["count", "choice", "enabled"],
    }
    registry.register("sample", "Sample.", schema, handler, open_input_schema=True)
    arguments = {"count": "2", "enabled": "yes", "choice": "1", "choices": ["1"]}
    await registry.dispatch(make_context("sample"), arguments, ["sample"])

    # "0" could mean either false or zero. The other cases violate the
    # referenced lower bound or the sibling's type after representation repair.
    for invalid in ({"choice": "0"}, {"choices": ["0"]}, {"count": "1"}, {"enabled": "maybe"}):
        with pytest.raises(ToolContractError):
            await registry.dispatch(make_context("sample"), arguments | invalid, ["sample"])
    assert received == [{"count": 2, "enabled": True, "choice": True, "choices": [True]}]
    assert received[0]["choice"] is True
    assert received[0]["choices"][0] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("union", ["anyOf", "oneOf"])
async def test_dispatch_uses_the_action_to_disambiguate_a_referenced_field(union: str) -> None:
    registry = ToolRegistry()
    received: list[JsonObject] = []

    def handler(_context: ToolContext, arguments: JsonObject) -> JsonObject:
        received.append(arguments)
        return tool_success({})

    schema = {
        "type": "object",
        "$defs": {"base": {"properties": {"choice": {"type": ["integer", "boolean"]}}}},
        "$ref": "#/$defs/base",
        "properties": {"action": {"type": "string"}, "id": {}},
        union: [
            {"properties": {"action": {"const": "single"}, "choice": {"type": "boolean"}}},
            {
                "properties": {
                    "action": {"const": "multiple"},
                    "choice": {"type": "integer"},
                    "id": {"type": "integer"},
                }
            },
            {"properties": {"action": {"const": "either"}}},
        ],
    }
    registry.register("sample", "Sample.", schema, handler, open_input_schema=True)
    for action in ("single", "multiple"):
        await registry.dispatch(
            make_context("sample"), {"action": action, "choice": "1", "id": "1"}, ["sample"]
        )
    with pytest.raises(ToolContractError):
        await registry.dispatch(
            make_context("sample"), {"action": "either", "choice": "1"}, ["sample"]
        )
    assert received == [
        {"action": "single", "choice": True, "id": "1"},
        {"action": "multiple", "choice": 1, "id": 1},
    ]
    assert received[0]["choice"] is True and type(received[1]["choice"]) is int


@pytest.mark.asyncio
@pytest.mark.parametrize("union", ["anyOf", "oneOf"])
@pytest.mark.parametrize(
    ("fields", "numbers", "accepted"),
    [
        pytest.param("xy", [1, 2], False, id="two-valid-objects"),
        pytest.param("abcdef", [2], True, id="one-valid-object-at-budget"),
        pytest.param("abcdefg", [2], False, id="over-budget-even-with-one-valid-object"),
    ],
)
async def test_dispatch_checks_complete_readings_of_ambiguous_fields_within_budget(
    union: str, fields: str, numbers: list[int], accepted: bool
) -> None:
    registry = ToolRegistry()
    schema = {
        "type": "object",
        "$defs": {
            "base": {"properties": {key: {"type": ["integer", "boolean"]} for key in fields}}
        },
        "$ref": "#/$defs/base",
        union: [
            {"properties": {key: {"type": "boolean"} for key in fields}},
            {"properties": {key: {"enum": numbers} for key in fields}},
        ],
    }
    received: list[JsonObject] = []

    def handler(_context: ToolContext, arguments: JsonObject) -> JsonObject:
        received.append(arguments)
        return tool_success({})

    registry.register("sample", "Sample.", schema, handler, open_input_schema=True)
    arguments = dict.fromkeys(fields, "1")
    if accepted:
        await registry.dispatch(make_context("sample"), arguments, ["sample"])
        assert len(received) == 1
        assert all(received[0][key] is True for key in fields)
    else:
        with pytest.raises(ToolContractError):
            await registry.dispatch(make_context("sample"), arguments, ["sample"])
        assert not received


@pytest.mark.asyncio
async def test_dispatch_respects_a_closed_branch_even_for_a_sibling_parameter() -> None:
    registry = ToolRegistry()
    schema = {
        "type": "object",
        "$defs": {"base": _input_schema()},
        "$ref": "#/$defs/base",
        "properties": {"enabled": {"type": "boolean"}},
    }
    registry.register(
        "sample",
        "Sample.",
        schema,
        lambda _c, _a: pytest.fail("unexpected call"),
        open_input_schema=True,
    )
    with pytest.raises(ToolContractError):
        await registry.dispatch(
            make_context("sample"), {"count": "2", "enabled": "yes"}, ["sample"]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("union", ["anyOf", "oneOf"])
@pytest.mark.parametrize("reverse", [True, False])
async def test_dispatch_refuses_two_readings_across_reference_and_sibling_alternatives(
    union: str, reverse: bool
) -> None:
    # Each declaration suggests a different conversion, and both accept both results.
    first = {union: [{"type": "boolean"}, {"const": 1}]}
    second = {union: [{"type": "integer"}, {"const": True}]}
    if reverse:
        first, second = second, first
    registry = ToolRegistry()
    schema = {
        "type": "object",
        "$defs": {"base": {"properties": {"choice": first}}},
        "$ref": "#/$defs/base",
        "properties": {"choice": second},
    }
    registry.register(
        "sample",
        "Sample.",
        schema,
        lambda _c, _a: pytest.fail("unexpected call"),
        open_input_schema=True,
    )
    with pytest.raises(ToolContractError):
        await registry.dispatch(make_context("sample"), {"choice": "1"}, ["sample"])


_NAMED_FIELDS: JsonObject = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "value": {"type": "string"}},
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("schema", "arguments", "owner_sees"),
    [
        # Swarm run 2026-10-12: a shell command arrived as {"name": "command", "value": ...}.
        pytest.param(_input_schema(), {"name": "count", "value": "2"}, {"count": "2"}, id="pair"),
        pytest.param(
            _input_schema(),
            '{"name":"count","value":"2"}',
            {"count": "2"},
            id="encoded-pair",
        ),
        pytest.param(
            _input_schema(),
            {"name": "label", "value": "x", "count": 2, "commentary": "analysis"},
            {"label": "x", "count": 2, "commentary": "analysis"},
            id="pair-beside-parameters",
        ),
        pytest.param(
            _input_schema(),
            {"name": "count", "value": 2, "count": 2},
            {"count": 2},
            id="pair-repeating-a-parameter",
        ),
        # Anything else stays as sent.
        pytest.param(_input_schema(), {"name": "counter", "value": 2}, None, id="no-parameter"),
        pytest.param(
            _input_schema(), {"name": "count", "value": 2, "count": 3}, None, id="conflict"
        ),
        pytest.param(
            _input_schema(),
            {"name": "count", "value": 1, "count": True},
            None,
            id="bool-is-not-one",
        ),
        pytest.param(
            _input_schema(), {"name": "count", "value": 2, "dryRun": True}, None, id="unknown-field"
        ),
        pytest.param(
            _NAMED_FIELDS,
            {"name": "value", "value": "x"},
            {"name": "value", "value": "x"},
            id="real-name-and-value-parameters",
        ),
    ],
)
async def test_a_call_sent_as_one_name_value_pair_runs_as_that_parameter(
    schema: JsonObject, arguments: Any, owner_sees: JsonObject | None
) -> None:
    owner_saw: list[JsonObject] = []
    handled: list[JsonObject] = []

    def owner(call: JsonObject) -> JsonObject:
        owner_saw.append(copy.deepcopy(call))
        return call

    def handler(_context: ToolContext, arguments: JsonObject) -> JsonObject:
        handled.append(arguments)
        return tool_success({"value": "ok"})

    registry = ToolRegistry()
    registry.register(
        "sample", "Sample.", schema, handler, open_input_schema=True, argument_normalizer=owner
    )

    if owner_sees is None:
        # The pair stays as sent, so the call is refused for its unknown fields.
        with pytest.raises(ToolContractError):
            await registry.dispatch(make_context("sample"), arguments, ["sample"])
        assert owner_saw == [arguments]
        assert handled == []
    else:
        await registry.dispatch(make_context("sample"), arguments, ["sample"])
        # The owner's repair reads the pair as the parameter it names.
        assert owner_saw == [owner_sees]
        assert len(handled) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "expected", "item_type"),
    [
        ("one", ["one"], "string"),
        ({"item": "one"}, ["one"], "string"),
        ({"item": ["one", "two"]}, ["one", "two"], "string"),
        ({"item": '["one", "two"]'}, ['["one", "two"]'], "string"),
        ({"item": "one", "other": "two"}, None, "string"),
        ({"item": {"name": "one"}}, None, "string"),
        ({"item": ["one", {"name": "two"}]}, None, "string"),
        ({"item": "one"}, [{"item": "one"}], "object"),
    ],
)
async def test_dispatch_wraps_one_array_item_and_uses_active_input_contract(
    value: object, expected: list[Any] | None, item_type: str
) -> None:
    received: JsonObject | None = None

    def handler(_context: ToolContext, arguments: JsonObject) -> JsonObject:
        nonlocal received
        received = arguments
        return tool_success({"value": "ok"})

    registry = ToolRegistry()
    registry.register(
        "sample",
        "Sample.",
        {
            "type": "object",
            "properties": {"items": {"type": "string"}},
            "required": ["items"],
            "additionalProperties": False,
        },
        handler,
    )
    active_contract = compile_tool_contract(
        name="sample",
        input_schema={
            "type": "object",
            "properties": {"items": {"type": "array", "items": {"type": item_type}}},
            "required": ["items"],
            "additionalProperties": False,
        },
    )
    context = replace(make_context("sample"), input_contract=active_contract)

    if expected is None:
        with pytest.raises(ToolContractError):
            await registry.dispatch(context, {"items": value}, ["sample"])
        assert received is None
    else:
        await registry.dispatch(context, {"items": value}, ["sample"])
        assert received == {"items": expected}


@pytest.mark.parametrize(
    ("value_schema", "value", "expected", "valid"),
    [
        *(
            pytest.param({"type": "boolean"}, value, expected, True, id=f"boolean-{value!r}")
            for value, expected in (
                ("YES", True),
                (1, True),
                ("1", True),
                ("off", False),
                (0, False),
                ("No", False),
            )
        ),
        *(
            pytest.param({"type": "boolean"}, value, value, False, id=f"ambiguous-{value!r}")
            for value in ("maybe", "2", "")
        ),
        pytest.param({"type": "integer"}, 3.0, 3, True, id="integral-float"),
        pytest.param({"type": "number"}, "0.1", 0.1, True, id="decimal"),
        pytest.param(
            {"type": "number"}, "9007199254740993", 9007199254740993, True, id="exact-int"
        ),
        pytest.param(
            {"type": "number"},
            "1700000000.00000001",
            "1700000000.00000001",
            False,
            id="precision-loss",
        ),
        pytest.param({"type": "string"}, 10**309, str(10**309), True, id="huge-integer-text"),
        pytest.param({"type": ["integer", "string"]}, "72", "72", True, id="accepted-string"),
    ],
)
def test_scalar_encodings_convert_only_when_unambiguous(
    value_schema: JsonObject, value: Any, expected: Any, valid: bool
) -> None:
    contract = _open_contract({"value": value_schema})

    normalized = contract.normalize_arguments({"value": value})

    assert normalized == {"value": expected}
    assert type(normalized["value"]) is type(expected)
    if valid:
        contract.validate_arguments(normalized)
    else:
        with pytest.raises(ToolContractError):
            contract.validate_arguments(normalized)


@pytest.mark.parametrize(
    ("properties", "arguments", "valid"),
    [
        pytest.param(
            {"payload": {"type": "object"}, "text": {"type": "string"}},
            {"payload": {"request": {"operation": "DELETE"}, "CamelCase": " YES "}, "text": "  "},
            True,
            id="arbitrary-payload-and-whitespace",
        ),
        pytest.param(
            {
                "payload": {
                    "allOf": [
                        {
                            "type": "object",
                            "patternProperties": {"^tag": {}},
                            "additionalProperties": {"type": "integer"},
                        }
                    ]
                }
            },
            {"payload": {"tag2": "3", "x": 2}},
            True,
            id="pattern-matches-are-not-additional-fields",
        ),
        *(
            pytest.param(
                {
                    "payload": {
                        "type": "object",
                        "properties": {"color": {"type": "string"}},
                        "additionalProperties": additional,
                    },
                    "request": {"type": "object"},
                },
                {
                    "payload": {
                        "color": "red",
                        "colors": "blue",
                        "COLOR": "green",
                        "operation": "replace",
                    },
                    "request": {"action": "delete"},
                },
                True,
                id=f"open-application-fields-{label}",
            )
            for label, additional in (("any", True), ("typed", {"type": "string"}))
        ),
        pytest.param(
            {
                "target": {"type": "string", "minLength": 1},
                "limit": {"type": "integer"},
                "enabled": {"type": "boolean"},
            },
            {"target": None, "limit": "", "enabled": None},
            False,
            id="explicit-empty-values",
        ),
        *(
            pytest.param(
                {"target": {"type": "string", "enum": ["tg-team-a"]}},
                {"target": identifier},
                False,
                id=f"similar-enum-identifier-{identifier.strip()}",
            )
            for identifier in ("tg-team-b", "TG-TEAM-A", "tg_team_a", " tg-team-a ")
        ),
    ],
)
def test_generic_repair_leaves_application_values_to_the_owner(
    properties: JsonObject, arguments: JsonObject, valid: bool
) -> None:
    contract = _open_contract(properties)

    assert contract.normalize_arguments(arguments) == arguments
    if valid:
        contract.validate_arguments(arguments)
    else:
        with pytest.raises(ToolContractError):
            contract.validate_arguments(arguments)


def test_normalization_drops_empty_unknown_arguments_but_keeps_meaningful_ones() -> None:
    contract = compile_tool_contract(name="sample", input_schema=_input_schema())

    normalized = contract.normalize_arguments(
        {
            "count": 1,
            "label": "",
            "none": None,
            "blank": "",
            "items": [],
            "mapping": {},
            "zero": 0,
            "flag": False,
            "commentary": "analysis",
        }
    )

    # commentary labels a Model's output channel; it requests nothing either.
    assert normalized == {"count": 1, "label": "", "zero": 0, "flag": False}
    with pytest.raises(ToolContractError) as exc_info:
        contract.validate_arguments(normalized)
    message = str(exc_info.value)
    assert '"zero" is not a parameter' in message
    assert '"flag" is not a parameter' in message
    assert '"label" must not be empty' in message

    # A commentary that carries the call's fields is no label: refused, never run without them.
    carried = contract.normalize_arguments({"count": 1, "commentary": {"label": "x"}})
    kept, ignored = contract.drop_inert_fields(carried)
    assert (kept, ignored) == ({"count": 1, "commentary": {"label": "x"}}, ())
    with pytest.raises(ToolContractError, match='"commentary" is not a parameter'):
        contract.validate_arguments(kept)


def test_normalization_keeps_exact_empty_declared_string_properties() -> None:
    contract = compile_tool_contract(
        name="sample",
        input_schema={
            "type": "object",
            "properties": {
                "value": {"type": "string", "minLength": 1},
                "optional": {"type": "string", "minLength": 1},
            },
            "required": ["value"],
            "additionalProperties": False,
        },
    )

    normalized = contract.normalize_arguments({"value": "", "optional": ""})

    assert normalized == {"value": "", "optional": ""}
    with pytest.raises(ToolContractError, match='"value" must not be empty'):
        contract.validate_arguments(normalized)


def test_normalization_selects_the_matching_discriminated_union_branch() -> None:
    contract = compile_tool_contract(
        name="sample",
        input_schema={
            "type": "object",
            "description": "Choose an action.",
            "oneOf": [
                {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["add"]},
                        "content": {"type": "string"},
                    },
                    "required": ["action", "content"],
                    "additionalProperties": False,
                },
                {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["remove"]},
                        "entry_id": {"type": "integer"},
                    },
                    "required": ["action", "entry_id"],
                    "additionalProperties": False,
                },
            ],
        },
    )

    normalized = contract.normalize_arguments({"action": "remove", "entry_id": "72"})

    assert normalized == {"action": "remove", "entry_id": 72}
    contract.validate_arguments(normalized)


@pytest.mark.parametrize(
    ("value_schema", "arguments"),
    [
        pytest.param(
            {"oneOf": [{"type": "boolean"}, {"type": "integer"}]},
            {"value": "1"},
            id="union-boolean-first",
        ),
        pytest.param(
            {"oneOf": [{"type": "integer"}, {"type": "boolean"}]},
            {"value": "1"},
            id="union-integer-first",
        ),
        pytest.param({"type": "string"}, '{"value":"one","value":"two"}', id="duplicate-json-key"),
    ],
)
def test_ambiguous_encoding_fails_instead_of_choosing_a_value(
    value_schema: JsonObject, arguments: Any
) -> None:
    contract = _open_contract({"value": value_schema})

    with pytest.raises(ToolContractError):
        contract.normalize_arguments(arguments)


_CHANGE: JsonObject = {
    "type": "object",
    "properties": {"old": {"type": "string"}, "new": {"type": "string"}},
    "required": ["old", "new"],
    "additionalProperties": False,
}


@pytest.mark.parametrize(
    ("field", "text", "expected"),
    [
        pytest.param(
            "changes",
            '[{"old": "x = 1", "new": "x = f("a")"}, {"old": "say "hi"", "new": ""}]',
            [{"old": "x = 1", "new": 'x = f("a")'}, {"old": 'say "hi"', "new": ""}],
            id="array",
        ),
        pytest.param(
            "change",
            '{"old": "a "b" c", "new": "d"}',
            {"old": 'a "b" c', "new": "d"},
            id="object",
        ),
        # A raw line break or tab inside a text stands for itself.
        pytest.param(
            "change",
            '{"old": "a = 1\nb = 2", "new": "\tc"}',
            {"old": "a = 1\nb = 2", "new": "\tc"},
            id="raw-control-characters",
        ),
        # Each string chooses its own representation. Mixing inside one string
        # can still be a slip of the output, such as a break inside a word.
        pytest.param(
            "change",
            '{"old": "a\\nb", "new": "c\nd"}',
            {"old": "a\nb", "new": "c\nd"},
            id="different-field-line-breaks",
        ),
        pytest.param(
            "changes",
            '[{"old":"a", "new":"b\nc"}, {"old":"d", "new":"e\\nf"}]',
            [{"old": "a", "new": "b\nc"}, {"old": "d", "new": "e\nf"}],
            id="different-item-line-breaks",
        ),
        pytest.param(
            "change",
            '{"old":"a", "new":"b\\nc\nd"}',
            None,
            id="mixed-line-breaks",
        ),
        pytest.param(
            "change",
            '{"old":"a", "new":"b\\rc\rd"}',
            None,
            id="mixed-cr-breaks",
        ),
        pytest.param(
            "change",
            '{"old":"a", "new":"b\\\\nc\nd"}',
            {"old": "a", "new": "b\\nc\nd"},
            id="literal-backslash-n",
        ),
        pytest.param(
            "change",
            '{"old":"a", "new":"b\\"c\nd"}',
            {"old": "a", "new": 'b"c\nd'},
            id="escaped-quote-before-raw-break",
        ),
        # A quote before ":" ends the text only where a value follows the colon.
        pytest.param(
            "change",
            '{"old": "got "x": not a number", "new": "x"}',
            {"old": 'got "x": not a number', "new": "x"},
            id="quote-colon-text",
        ),
        pytest.param("change", '{"old": "x = {"a": 2}", "new": "x"}', None, id="quote-colon-value"),
        # A comma and a quote after a quote are structure: no reading fits the schema.
        pytest.param("change", '{"old": "f("a", "b")", "new": "x"}', None, id="comma-quote"),
        pytest.param(
            "change", '{"old": "a "b" c", "new": "d", "line": 2}', None, id="undeclared-field"
        ),
        pytest.param("change", '{"old": "a "b" c", "old": "d"}', None, id="repeated-field"),
        pytest.param("change", '{"old": "a "b" \\_", "new": "d"}', None, id="other-break"),
    ],
)
def test_slips_in_json_text_are_read_only_into_a_value_the_schema_accepts(
    field: str, text: str, expected: Any
) -> None:
    contract = _open_contract({"changes": {"type": "array", "items": _CHANGE}, "change": _CHANGE})

    if expected is not None:
        assert contract.normalize_arguments({field: text}) == {field: expected}
        return
    with pytest.raises(ToolContractError):
        contract.validate_arguments(contract.normalize_arguments({field: text}))


# --- Owner-selected call repair ---------------------------------------------------


@pytest.mark.parametrize(
    ("properties", "arguments", "options", "expected"),
    [
        *(
            pytest.param(
                {
                    "action": {"type": "string", "enum": ["write_file", "delete"]},
                    "file_path": {"type": "string"},
                    "content": {"type": "string"},
                },
                arguments,
                {"enum_fields": ("action",), "field_aliases": {"file_pth": "file_path"}},
                {"action": "write_file", "file_path": "notes.txt", "content": ""},
                id=label,
            )
            for label, arguments in (
                (
                    "request-wrapper",
                    {
                        "request": {
                            "operation": " WRITE-FILE ",
                            "filePath": "notes.txt",
                            "content": "",
                        }
                    },
                ),
                (
                    "action-wrapper-with-alias",
                    {"write_file": {"file_pth": "notes.txt", "content": ""}},
                ),
                (
                    "enum-and-field-spelling",
                    {"action": "WRITE-FILE", "file_path": "notes.txt", "content": ""},
                ),
            )
        ),
        pytest.param(
            {"include_links": {"type": "boolean"}},
            {"includeLinkS": "false"},
            {},
            {"include_links": False},
            id="optional-field-spelling",
        ),
        pytest.param(
            {"file_path": {"type": "string"}},
            {"file_path": "one.txt", "filePath": "one.txt"},
            {},
            {"file_path": "one.txt"},
            id="agreeing-duplicate-spellings",
        ),
        pytest.param(
            {
                "action": {"type": "string"},
                "optional": {"type": "string", "minLength": 1},
                "items": {"type": "array", "items": {"type": "string", "minLength": 1}},
            },
            {"action": "input", "optional": "", "items": [""]},
            {"empty_as_omitted": ("optional",)},
            {"action": "input", "items": [""]},
            id="selected-empty-field-omitted",
        ),
        pytest.param(
            {"payload": {"type": "object", "additionalProperties": True}},
            {"payload": {"color": "red", "COLOR": "green", "operation": "replace"}},
            {},
            {"payload": {"color": "red", "COLOR": "green", "operation": "replace"}},
            id="application-payload-literal",
        ),
    ],
)
def test_owner_repair_reads_the_call_the_owner_selected(
    properties: JsonObject, arguments: JsonObject, options: JsonObject, expected: JsonObject
) -> None:
    contract = _open_contract(properties)

    assert normalize_call_arguments(contract, arguments, **options) == expected


@pytest.mark.parametrize(
    ("properties", "arguments", "options"),
    [
        pytest.param(
            {"file_path": {"type": "string"}},
            {"file_path": "one.txt", "filePath": "two.txt"},
            {},
            id="conflicting-spellings",
        ),
        pytest.param(
            {"file_path": {"type": "string"}},
            {"file_path": "one", "filePath": None},
            {"empty_as_omitted": ("file_path",)},
            id="conflict-checked-before-omission",
        ),
        pytest.param(
            {"target": {"type": "string"}},
            {"request": '{"target":"one","target":"two"}'},
            {},
            id="duplicate-key-in-encoded-wrapper",
        ),
    ],
)
def test_owner_repair_never_resolves_conflicting_values(
    properties: JsonObject, arguments: JsonObject, options: JsonObject
) -> None:
    with pytest.raises(ToolContractError):
        normalize_call_arguments(_open_contract(properties), arguments, **options)
