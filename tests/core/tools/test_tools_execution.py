"""Tools: ToolExecutor calls, their ToolContext, failure envelopes and scheduling."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, override

import pytest

from core.extensions._callbacks import detach_extension_task
from core.permissions import PermissionDenied, PermissionRefusal
from core.tools import (
    ToolCall,
    ToolContext,
    ToolContractError,
    ToolExecutionConfig,
    ToolExecutor,
    ToolNotAllowedError,
    ToolRegistry,
    model_names,
    tool_failure,
    tool_failure_for_exception,
    tool_success,
)
from core.tools.tools import offload_tool_handler
from tests.core.tools.tools_test_support import (
    READ_FILE_SCHEMA,
    JsonObject,
    make_execution_config,
    register_read_file,
)


async def _run_one(
    registry: ToolRegistry,
    name: str,
    arguments: Any = None,
    *,
    allowed_tools: list[str] | None = None,
    **config: Any,
) -> JsonObject:
    [result] = await ToolExecutor(registry).execute_many(
        [ToolCall(id="call-1", name=name, arguments={} if arguments is None else arguments)],
        make_execution_config(
            allowed_tools=["*"] if allowed_tools is None else allowed_tools, **config
        ),
    )
    return result


# --- The call's ToolContext ------------------------------------------------------


@pytest.mark.parametrize("spelling", ["~", "~/file.txt", "./~file.txt", "~$Report.docx"])
@pytest.mark.asyncio
async def test_tool_paths_expand_home_without_retargeting_literal_names(tmp_path, spelling):
    if spelling == "~$Report.docx" and os.name != "nt":
        pytest.skip("POSIX retains its named-user home syntax")
    registry = ToolRegistry()
    seen = []

    def probe(context: ToolContext, arguments: JsonObject) -> JsonObject:
        seen.append(context.resolve_path(spelling, access="display"))
        return tool_success({})

    registry.register("probe", "Probe paths.", {"type": "object"}, probe)
    await _run_one(registry, "probe", workspace=tmp_path)
    expected = (
        Path.home() / spelling[2:]
        if spelling.startswith("~/")
        else Path.home()
        if spelling == "~"
        else tmp_path / spelling
    )
    assert seen == [expected.resolve()]


_WINDOWS_ONLY = pytest.mark.skipif(os.name != "nt", reason="Windows path grammar")
_POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="POSIX path grammar")


@pytest.mark.parametrize(
    ("spelling", "access", "expected"),
    [
        pytest.param("{url}", "write", "intended/out.txt", id="file-url"),
        pytest.param("{url}%00", "write", None, id="nul-in-file-url"),
        pytest.param("file://[bad/out.txt", "write", None, id="malformed-file-url"),
        pytest.param('"{url}"', "read", "intended/out.txt", id="quoted", marks=_WINDOWS_ONLY),
        pytest.param(" out.txt \n", "write", "ws/out.txt", id="padded", marks=_WINDOWS_ONLY),
        pytest.param(
            "\t{url}\r\n", "read", "intended/out.txt", id="padded-url", marks=_WINDOWS_ONLY
        ),
        pytest.param(" out.txt", "write", "ws/ out.txt", id="leading-space"),
        pytest.param("out.txt ", "write", None, id="trailing-space", marks=_WINDOWS_ONLY),
        pytest.param(' "out.txt "\n', "write", None, id="quoted-space", marks=_WINDOWS_ONLY),
        pytest.param("out.txt. \n", "write", None, id="padded-dot", marks=_WINDOWS_ONLY),
        pytest.param(
            " out.txt \n", "write", "ws/ out.txt \n", id="literal-padding", marks=_POSIX_ONLY
        ),
        pytest.param(Path(" out.txt \n"), "read", "ws/ out.txt \n", id="literal-path-object"),
        pytest.param("file:notes.txt", "read", "ws/file:notes.txt", id="name", marks=_POSIX_ONLY),
        pytest.param("file://elsewhere.invalid/a", "read", None, id="remote", marks=_POSIX_ONLY),
        # Windows resolved these below the server process's working directory.
        pytest.param("notes/10:30/x.md", "read", None, id="colon-in-folder", marks=_WINDOWS_ONLY),
        pytest.param("{drive}:notes.txt", "read", None, id="drive-folder", marks=_WINDOWS_ONLY),
        pytest.param(
            "{same_drive}notes.txt", "write", None, id="current-drive-folder", marks=_WINDOWS_ONLY
        ),
        # A final name with ":" reads an alternate data stream, but cannot be written.
        pytest.param("10:30.md", "read", "ws/10:30.md", id="stream", marks=_WINDOWS_ONLY),
        pytest.param("10:30.md", "write", None, id="colon-in-name", marks=_WINDOWS_ONLY),
        pytest.param('["C:/notes.txt', "read", None, id="unfinished-list", marks=_WINDOWS_ONLY),
        pytest.param("[notes].txt", "write", "ws/[notes].txt", id="brackets-in-name"),
        pytest.param('["notes', "write", 'ws/["notes', id="posix-quote-in-name", marks=_POSIX_ONLY),
    ],
)
@pytest.mark.asyncio
async def test_tool_paths_take_file_urls_and_refuse_names_that_lead_elsewhere(
    tmp_path: Path, spelling: str | Path, access: Any, expected: str | None
) -> None:
    other_drive = "R" if tmp_path.drive.upper().startswith("Q") else "Q"
    if isinstance(spelling, str):
        spelling = spelling.format(
            url=(tmp_path / "intended" / "out.txt").as_uri(),
            drive=other_drive,
            same_drive=tmp_path.drive,
        )
    registry = ToolRegistry()
    seen = []

    def probe(context: ToolContext, arguments: JsonObject) -> JsonObject:
        seen.append(context.resolve_path(spelling, access=access))
        return tool_success({})

    registry.register("probe", "Probe paths.", {"type": "object"}, probe)
    result = await _run_one(registry, "probe", workspace=tmp_path / "ws")

    if expected is None:
        assert (result["error"]["code"], seen) == ("invalid_arguments", [])
        if str(spelling).startswith('["'):
            assert "one path" in result["error"]["message"]
    else:
        assert seen == [(tmp_path / expected).resolve()]


@pytest.mark.asyncio
async def test_handler_context_carries_the_run_configuration(tmp_path: Path) -> None:
    # Keep positional constructors and class patterns from before API 48 intact.
    for contract in (ToolExecutionConfig, ToolContext):
        assert "temporary_agent" not in contract.__match_args__
        assert "received_results_hook" not in contract.__match_args__
        assert "_received_results_hook" not in contract.__match_args__
    registry = ToolRegistry()
    events: list[tuple[str, JsonObject]] = []
    notes: list[str] = []
    cancel_registrations: list[tuple[str, Callable[[], None]]] = []
    seen: JsonObject = {}

    async def emit(event_type: str, payload: JsonObject) -> None:
        events.append((event_type, payload))

    async def probe(context: ToolContext, arguments: JsonObject) -> JsonObject:
        await context.emit("tool_progress", {"step": 1})
        context.add_note("reminder")
        context.on_cancel(lambda: None)
        seen.update(
            effective_cwd=context.effective_cwd,
            temporary_agent=context.temporary_agent,
            skill_env_keys=context.skill_env_keys,
            resolved=context.resolve_path("src/main.py", access="display"),
            run_cancelled=context.is_cancelled(),
            call_cancelled=context.was_cancelled_by_user(),
        )
        return tool_success({})

    registry.register("probe", "Probe the call context.", {"type": "object"}, probe)

    result = await _run_one(
        registry,
        "probe",
        workspace=tmp_path / "workspace",
        cwd=tmp_path / "repo",
        temporary_agent=True,
        skill_env_keys=("TEST_SKILL_KEY",),
        emit_hook=emit,
        note_hook=notes.append,
        cancellation_hook=lambda: True,
        tool_call_cancel_registrar=lambda call_id, callback: cancel_registrations.append(
            (call_id, callback)
        ),
        tool_call_cancel_check=lambda call_id: call_id == "call-1",
    )

    assert result == tool_success({})
    assert seen == {
        "effective_cwd": tmp_path / "repo",
        "temporary_agent": True,
        "skill_env_keys": ("TEST_SKILL_KEY",),
        "resolved": (tmp_path / "repo" / "src" / "main.py").resolve(),
        "run_cancelled": True,
        "call_cancelled": True,
    }
    assert events == [("tool_progress", {"step": 1})]
    assert notes == ["reminder"]
    assert [call_id for call_id, _callback in cancel_registrations] == ["call-1"]


@pytest.mark.asyncio
async def test_handler_context_without_run_hooks_uses_the_workspace_and_ignores_hooks() -> None:
    registry = ToolRegistry()
    seen: JsonObject = {}

    async def probe(context: ToolContext, arguments: JsonObject) -> JsonObject:
        await context.emit("tool_progress", {"step": 1})
        context.add_note("reminder")
        context.on_cancel(lambda: None)
        seen.update(
            effective_cwd=context.effective_cwd,
            run_cancelled=context.is_cancelled(),
            call_cancelled=context.was_cancelled_by_user(),
        )
        return tool_success({})

    registry.register("probe", "Probe the call context.", {"type": "object"}, probe)

    assert await _run_one(registry, "probe") == tool_success({})
    assert seen == {
        "effective_cwd": Path("workspace"),
        "run_cancelled": False,
        "call_cancelled": False,
    }


# --- Calls that never reach a handler -------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "allowed_tools", "listed", "model_name", "expected"),
    [
        pytest.param(
            "missing_tool",
            ["read_file", "hidden"],
            None,
            None,
            tool_failure(
                "tool_not_found",
                "Unknown Tool: missing_tool. Call one of the available Tools instead: read_file.",
            ),
            id="unknown-names-offered-tools",
        ),
        pytest.param(
            "missing_tool",
            ["read_file", "denied"],
            ("read_file",),
            None,
            tool_failure(
                "tool_not_found",
                "Unknown Tool: missing_tool. Call one of the available Tools instead: read_file.",
            ),
            id="unknown-names-only-tools-the-request-listed",
        ),
        pytest.param(
            "missing_tool",
            ["read_file", "denied", "loader", "lazy"],
            ("read_file", "loader", "lazy"),
            None,
            tool_failure(
                "tool_not_found",
                "Unknown Tool: missing_tool. "
                "Call one of the available Tools instead: lazy, loader, read_file.",
            ),
            id="unknown-names-listed-internal-and-on-demand-tools",
        ),
        pytest.param(
            "missing_tool",
            [],
            None,
            None,
            tool_failure(
                "tool_not_found", "Unknown Tool: missing_tool. No Tools are available in this Run."
            ),
            id="unknown-without-offered-tools",
        ),
        pytest.param(
            "read_file",
            [],
            None,
            None,
            tool_failure("tool_not_allowed", "Tool not allowed: read_file."),
            id="not-allowed",
        ),
        pytest.param(
            "read_file",
            [],
            None,
            "host_read",
            tool_failure("tool_not_allowed", "Tool not allowed: host_read."),
            id="not-allowed-under-its-model-name",
        ),
    ],
)
async def test_unknown_or_disallowed_tool_becomes_a_failed_result(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    allowed_tools: list[str],
    listed: tuple[str, ...] | None,
    model_name: str | None,
    expected: JsonObject,
) -> None:
    if model_name is not None:
        monkeypatch.setattr(model_names, "_MODEL_NAMES", {"read_file": model_name})
    registry = ToolRegistry()
    register_read_file(registry)
    registry.register(
        "hidden", "Deferred Tool.", {"type": "object"}, lambda _c, _a: {}, deferred=True
    )
    registry.register("denied", "Not allowed.", {"type": "object"}, lambda _c, _a: {})
    registry.register("loader", "Internal.", {"type": "object"}, lambda _c, _a: {}, internal=True)
    registry.register("lazy", "On demand.", {"type": "object"}, lambda _c, _a: {})

    # A request that lists Tools (its input contracts) names only those; "denied" is
    # allowed but was not listed in the request. An internal Tool counts once the
    # request lists it, and an On-demand Tool ("lazy") counts as callable before it
    # is loaded.
    config: dict[str, Any] = {}
    if listed is not None:
        config["input_contracts"] = {tool: registry.get(tool).contract for tool in listed}
        config["loadable_tools"] = {tool: {"name": tool} for tool in listed if tool == "lazy"}
    # Arguments that fit none of the Tools: the message lists them all.
    result = await _run_one(
        registry, name, {"file": "SOUL.md"}, allowed_tools=allowed_tools, **config
    )

    assert result == expected


_EMPTY_CALL = (
    "Nothing was run: the call arrived with no arguments at all. If you sent some, the call "
    "was garbled on the way: send the complete call again."
)
_MARKUP_CALL = (
    "Nothing was run: the call arrived with tool-call markup in the argument name "
    '"parameter=path", so it was garbled on the way. Send the complete call again.'
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "arguments", "hint"),
    [
        ("pash", {"path": "SOUL.md"}, "These arguments fit read_file; call read_file with them."),
        (
            "pash",
            {"action": "post", "text": "Done."},
            "These arguments fit board; call board with them.",
        ),
        (
            "pash",
            {"action": "read", "page_id": "w2"},
            "These arguments fit wiki; call wiki with them.",
        ),
        # Two Tools take a read action; a required action is missing; an action the
        # one Tool with such fields does not have.
        (
            "pash",
            {"action": "read"},
            "Call one of the available Tools instead: board, read_file, wiki.",
        ),
        (
            "pash",
            {"text": "noop"},
            "Call one of the available Tools instead: board, read_file, wiki.",
        ),
        (
            "pash",
            {"action": "delete", "text": "Done."},
            "Call one of the available Tools instead: board, read_file, wiki.",
        ),
        # A call garbled on the way (a Provider's parser split the Model's tool-call
        # markup wrongly, Swarm run 2026-10-13: "powerhellsparameter" with {} 10 times):
        # it is asked for again complete, with the one Tool its name clearly resembles,
        # which is never run.
        ("read_filesparameter", {}, f"{_EMPTY_CALL} The closest available Tool is read_file."),
        ("pash", {}, f"{_EMPTY_CALL} Available Tools: board, read_file, wiki."),
        (
            "read_filethrough",
            {"description": "x", "parameter=path": "SOUL.md"},
            f"{_MARKUP_CALL} The closest available Tool is read_file.",
        ),
    ],
)
async def test_an_unknown_tool_names_the_one_tool_its_arguments_fit(
    name: str, arguments: JsonObject, hint: str
) -> None:
    registry = ToolRegistry()
    register_read_file(registry)
    for tool, actions, fields in (
        ("board", ["read", "post"], ("text", "message_id")),
        ("wiki", ["read", "update"], ("page_id",)),
    ):
        registry.register(
            tool,
            f"Use the {tool}.",
            {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": actions},
                    **{field: {"type": "string"} for field in fields},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
            lambda _context, _arguments: tool_success({}),
        )

    result = await _run_one(registry, name, arguments)

    # The fitting or closest Tool is named, never run.
    assert result == tool_failure("tool_not_found", f"Unknown Tool: {name}. {hint}")


@pytest.mark.asyncio
async def test_session_scoped_dispatch_checks_grant_before_allowlist() -> None:
    registry = ToolRegistry()
    registry.register(
        name="inbox",
        description="Read this Session's inbox.",
        parameters={"type": "object"},
        handler=lambda _context, _arguments: tool_success({}),
        session_scoped=True,
    )

    unavailable = await _run_one(registry, "inbox", allowed_tools=[])
    denied = await _run_one(registry, "inbox", allowed_tools=[], session_tool_grants=("inbox",))
    granted = await _run_one(
        registry, "inbox", allowed_tools=["inbox"], session_tool_grants=("inbox",)
    )

    assert unavailable["error"]["code"] == "inbox_unavailable"
    assert denied["error"]["code"] == "tool_not_allowed"
    assert granted["ok"] is True


@pytest.mark.asyncio
async def test_non_object_arguments_become_a_failed_result() -> None:
    registry = ToolRegistry()
    register_read_file(registry)

    result = await _run_one(registry, "read_file", [])

    assert result == tool_failure(
        "invalid_arguments",
        "read_file was not run:\n"
        "- Arguments must be a JSON object of named parameters; received an array.\n"
        "read_file parameters: path (required).",
    )


@pytest.mark.asyncio
async def test_exact_provider_contract_flows_to_dispatch_validation() -> None:
    registry = ToolRegistry()
    handler_calls: list[JsonObject] = []

    def handler(_context: ToolContext, arguments: JsonObject) -> JsonObject:
        handler_calls.append(arguments)
        return tool_success({})

    registry.register(
        "read_file",
        "Read a UTF-8 text file from the workspace.",
        READ_FILE_SCHEMA,
        handler,
    )
    definitions = [
        {
            "name": "read_file",
            "description": "Read only the public README.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "enum": ["README.md"]}},
                "required": ["path"],
                "additionalProperties": False,
            },
        }
    ]
    contracts = registry.contracts_for_provider_definitions(definitions)

    result = await _run_one(
        registry,
        "read_file",
        {"path": "SECRET.md"},
        allowed_tools=["read_file"],
        input_contracts=contracts,
    )

    assert result["error"]["code"] == "invalid_arguments"
    assert handler_calls == []
    with pytest.raises(ToolContractError):
        contracts["read_file"].validate_arguments({"path": "SECRET.md"})


def test_provider_contract_preserves_json_types_in_the_schema() -> None:
    registry = ToolRegistry()
    tool = registry.register(
        "probe",
        "Accept one value.",
        {
            "type": "object",
            "properties": {"value": {"const": 1}},
            "additionalProperties": False,
        },
        lambda _context, _arguments: tool_success({}),
    )
    definitions = registry.provider_definitions()
    assert registry.contracts_for_provider_definitions(definitions)["probe"] is tool.contract

    definitions[0]["parameters"]["properties"]["value"]["const"] = True
    contract = registry.contracts_for_provider_definitions(definitions)["probe"]
    contract.validate_arguments({"value": True})
    with pytest.raises(ToolContractError):
        contract.validate_arguments({"value": 1})


# --- Handler outcomes -----------------------------------------------------------


_REFUSAL = PermissionRefusal(
    access="read",
    target="/outside/a.txt",
    reason="not_permitted",
    base="work_area",
    allowed=("/project",),
)


class _UnreadableDetail:
    @override
    def __str__(self) -> str:
        raise ValueError("Cannot represent this value as text")


def _unknown_state(cause: str) -> str:
    return (
        f"probe failed while running: {cause} It is unknown how much of the call took effect. "
        "Check the current state before you call probe again."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raised_by", "error", "failure", "logged"),
    [
        pytest.param(
            "normalizer",
            ValueError("probe shows one file per call. Send one call per file."),
            tool_failure(
                "invalid_arguments", "probe shows one file per call. Send one call per file."
            ),
            False,
            id="argument-repair-refusal",
        ),
        pytest.param(
            "normalizer",
            TypeError("'NoneType' object is not iterable"),
            tool_failure(
                "invalid_arguments", "probe was not run: 'NoneType' object is not iterable"
            ),
            True,
            id="argument-repair-defect",
        ),
        pytest.param(
            "normalizer",
            ValueError(_UnreadableDetail()),
            tool_failure_for_exception("probe", ToolContractError()),
            False,
            id="unprintable-argument-refusal",
        ),
        pytest.param(
            "normalizer",
            TypeError(_UnreadableDetail()),
            tool_failure("invalid_arguments", "probe was not run: TypeError"),
            True,
            id="unprintable-argument-defect",
        ),
        pytest.param(
            "extension-normalizer",
            asyncio.CancelledError(),
            tool_failure("invalid_arguments", "probe was not run: CancelledError"),
            True,
            id="extension-argument-repair-cancelled-itself",
        ),
        pytest.param(
            "handler",
            ToolContractError("probe was not run: mode must be fast or slow."),
            tool_failure("invalid_arguments", "probe was not run: mode must be fast or slow."),
            False,
            id="handler-refusal",
        ),
        pytest.param(
            "handler",
            ToolNotAllowedError(),
            tool_failure("tool_not_allowed", "Tool not allowed: probe."),
            False,
            id="registry-refusal-without-message",
        ),
        pytest.param(
            "handler",
            PermissionDenied(_REFUSAL),
            tool_failure("permission_denied", _REFUSAL.message(tool="probe"), retryable=False),
            False,
            id="permission-refusal",
        ),
        pytest.param(
            "handler",
            ValueError("extension change is unavailable"),
            tool_failure(
                "tool_execution_error", _unknown_state("extension change is unavailable.")
            ),
            True,
            id="handler-value-error",
        ),
        pytest.param(
            "handler",
            RuntimeError("boom"),
            tool_failure("tool_execution_error", _unknown_state("boom.")),
            True,
            id="handler-crash",
        ),
        pytest.param(
            "handler",
            SystemExit(2),
            tool_failure("tool_execution_error", _unknown_state("SystemExit.")),
            True,
            id="handler-exit",
        ),
        pytest.param(
            "extension-worker",
            SystemExit(2),
            tool_failure("tool_execution_error", _unknown_state("SystemExit.")),
            True,
            id="extension-worker-exit",
        ),
        pytest.param(
            "extension-admission",
            AssertionError("must not run"),
            tool_failure(
                "tool_not_ready",
                "probe was not run: An earlier Extension callback is still running.",
                retryable=True,
            ),
            False,
            id="extension-owner-unavailable",
        ),
        pytest.param(
            "extension-child-task",
            SystemExit(2),
            tool_failure("tool_execution_error", _unknown_state("SystemExit.")),
            True,
            id="extension-child-exit",
        ),
        pytest.param(
            "handler",
            RuntimeError(_UnreadableDetail()),
            tool_failure("tool_execution_error", _unknown_state("RuntimeError.")),
            True,
            id="unprintable-handler-error",
        ),
        pytest.param(
            "handler",
            TimeoutError(),
            tool_failure("tool_execution_error", _unknown_state("TimeoutError.")),
            True,
            id="handler-error-without-message",
        ),
    ],
)
async def test_failure_code_follows_the_phase_that_raised(
    caplog: pytest.LogCaptureFixture,
    raised_by: str,
    error: BaseException,
    failure: JsonObject,
    logged: bool,
) -> None:
    """Only argument handling and an explicit refusal report the call as not run.

    Anything else a handler raises leaves the call's effects unknown, whatever
    its type: a ValueError after an effect must not read as invalid arguments.
    """
    effects: list[str] = []

    def normalizer(arguments: JsonObject) -> JsonObject:
        if raised_by in {"normalizer", "extension-normalizer"}:
            raise error
        return arguments

    def handler(_context: ToolContext, _arguments: JsonObject) -> JsonObject:
        effects.append("sent")
        raise error

    async def child_task(context: ToolContext, arguments: JsonObject) -> JsonObject:
        async def library() -> JsonObject:
            return handler(context, arguments)

        return await asyncio.create_task(library())

    registry = ToolRegistry()
    registry.register(
        "probe",
        "Probe failures.",
        {"type": "object"},
        child_task if raised_by == "extension-child-task" else handler,
        extension="owner" if raised_by.startswith("extension-") else None,
        argument_normalizer=normalizer,
    )

    register_read_file(registry)
    unfinished = asyncio.get_running_loop().create_future()
    if raised_by == "extension-admission":
        detach_extension_task(unfinished, extension_name="owner", description="test callback")
    try:
        with caplog.at_level(logging.ERROR, logger="vbot.tools"):
            result, sibling = await ToolExecutor(registry).execute_many(
                [
                    ToolCall(id="probe", name="probe", arguments={"files": ["a.txt", "b.txt"]}),
                    ToolCall(id="other", name="read_file", arguments={"path": "ok.txt"}),
                ],
                make_execution_config(allowed_tools=["*"]),
            )
    finally:
        unfinished.set_result(None)

    assert result == failure
    assert sibling == tool_success({"content": "read ok.txt", "tool_call_id": "other"})
    assert effects == (
        []
        if raised_by in {"normalizer", "extension-normalizer", "extension-admission"}
        else ["sent"]
    )
    crashes = [record for record in caplog.records if "crashed unexpectedly" in record.getMessage()]
    assert bool(crashes) is logged
    assert all(record.exc_info is not None for record in crashes)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "result_schema", "message"),
    [
        pytest.param(
            lambda _context, _arguments: {"content": "not enveloped"},
            None,
            "envelope",
            id="not-an-envelope",
        ),
        pytest.param(
            lambda _context, _arguments: tool_success({"path": Path("README.md")}),
            None,
            "not JSON-serializable",
            id="not-serializable",
        ),
        pytest.param(
            lambda _context, _arguments: tool_success({"number": float("nan")}),
            None,
            "not JSON-serializable",
            id="not-finite",
        ),
        pytest.param(
            lambda _context, _arguments: tool_success({"nested": {(1, 2): "value"}}),
            None,
            "not JSON-serializable",
            id="tuple-key",
        ),
        pytest.param(
            lambda _context, _arguments: tool_success({"wrong": True}),
            {
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
                "additionalProperties": False,
            },
            "value",
            id="violates-result-schema",
        ),
    ],
)
async def test_unusable_handler_result_becomes_a_failed_result(
    handler: Callable[[ToolContext, JsonObject], JsonObject],
    result_schema: JsonObject | None,
    message: str,
) -> None:
    registry = ToolRegistry()
    registry.register(
        "probe", "Probe handler outcomes.", {"type": "object"}, handler, result_schema=result_schema
    )

    result = await _run_one(registry, "probe")

    assert result["ok"] is False
    assert result["error"]["code"] == "invalid_tool_result"
    assert message in result["error"]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog_change", ["remove", "replace"])
@pytest.mark.parametrize("valid_result", [False, True])
async def test_running_call_keeps_its_result_contract(
    catalog_change: str, valid_result: bool
) -> None:
    registry = ToolRegistry()
    started = asyncio.Event()
    resume = asyncio.Event()
    effects: list[str] = []
    result = tool_success({"value": "completed" if valid_result else 1})

    async def handler(_context: ToolContext, _arguments: JsonObject) -> JsonObject:
        started.set()
        await resume.wait()
        effects.append("completed")
        return result

    original = registry.register(
        "dynamic",
        "Test Tool.",
        {"type": "object"},
        handler,
        result_schema={
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
            "additionalProperties": False,
        },
    )
    task = asyncio.create_task(_run_one(registry, "dynamic", allowed_tools=["dynamic"]))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        candidates = []
        if catalog_change == "replace":
            candidates.append(
                ToolRegistry().register(
                    "dynamic",
                    "Replacement Tool.",
                    {"type": "object"},
                    lambda _context, _arguments: tool_success({"value": 2}),
                    result_schema={
                        "type": "object",
                        "properties": {"value": {"type": "integer"}},
                        "required": ["value"],
                        "additionalProperties": False,
                    },
                )
            )
        registry.replace_owned_tools([original], candidates)
    finally:
        resume.set()
        completed = await task

    assert effects == ["completed"]
    if valid_result:
        assert completed == result
    else:
        assert completed["error"]["code"] == "invalid_tool_result"


# --- Scheduling -----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("abort_kind", ["base_exception", "child_cancel", "parent_cancel"])
async def test_parallel_abort_drains_siblings_before_propagating(abort_kind: str) -> None:
    class ToolAbort(BaseException):
        pass

    registry = ToolRegistry()
    sibling_started = asyncio.Event()
    sibling_settled = asyncio.Event()
    cleanup_started = asyncio.Event()
    cleanup_release = asyncio.Event()
    abort = asyncio.CancelledError() if abort_kind != "base_exception" else ToolAbort()
    side_effects = []

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        if context.tool_call_id == "abort":
            await sibling_started.wait()
            if abort_kind == "parent_cancel":
                await asyncio.Event().wait()
            raise abort
        sibling_started.set()
        try:
            await asyncio.Event().wait()
            side_effects.append("unexpected")
        finally:
            cleanup_started.set()
            await cleanup_release.wait()
            sibling_settled.set()
        return tool_success({})

    registry.register("abort_probe", "Test probe.", {"type": "object"}, handler)
    task = asyncio.create_task(
        ToolExecutor(registry).execute_many(
            [
                ToolCall(id="abort", name="abort_probe", arguments={}),
                ToolCall(id="sibling", name="abort_probe", arguments={}),
            ],
            make_execution_config(allowed_tools=["*"]),
        )
    )
    await asyncio.wait_for(sibling_started.wait(), timeout=1)
    if abort_kind == "parent_cancel":
        task.cancel()
    try:
        await asyncio.wait_for(cleanup_started.wait(), timeout=1)
        assert not task.done()
    finally:
        cleanup_release.set()
    with pytest.raises(type(abort)):
        await asyncio.wait_for(task, timeout=1)
    assert sibling_settled.is_set()
    assert side_effects == []


@pytest.mark.asyncio
async def test_calls_of_one_tool_overlap_and_keep_their_order() -> None:
    registry = ToolRegistry()
    started: list[str] = []
    release_first = asyncio.Event()

    async def slow_handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        started.append(context.tool_call_id)
        if context.tool_call_id == "call-1":
            # Completes only once call-2 runs, so both calls must be in flight together.
            await release_first.wait()
        else:
            release_first.set()
        return tool_success({"id": context.tool_call_id})

    registry.register("slow", "Slow tool for testing.", {"type": "object"}, slow_handler)

    results = await ToolExecutor(registry).execute_many(
        [
            ToolCall(id="call-1", name="slow", arguments={}),
            ToolCall(id="call-2", name="slow", arguments={}),
        ],
        make_execution_config(allowed_tools=["*"]),
    )

    assert started == ["call-1", "call-2"]
    assert results == [tool_success({"id": "call-1"}), tool_success({"id": "call-2"})]


@pytest.mark.asyncio
async def test_serial_tool_is_a_barrier_between_parallel_safe_groups() -> None:
    registry = ToolRegistry()
    events: list[str] = []
    active_safe_calls = 0

    async def safe_handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        nonlocal active_safe_calls
        active_safe_calls += 1
        events.append(f"start:{context.tool_call_id}")
        await asyncio.sleep(0.01)
        events.append(f"end:{context.tool_call_id}")
        active_safe_calls -= 1
        return tool_success({"id": context.tool_call_id})

    async def serial_handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        assert active_safe_calls == 0
        events.append(f"start:{context.tool_call_id}")
        await asyncio.sleep(0)
        events.append(f"end:{context.tool_call_id}")
        return tool_success({"id": context.tool_call_id})

    registry.register(
        "safe",
        "Parallel-safe tool for testing.",
        {"type": "object"},
        safe_handler,
        parallel_safe=True,
    )
    registry.register(
        "serial",
        "Serial tool for testing.",
        {"type": "object"},
        serial_handler,
        parallel_safe=False,
    )

    results = await ToolExecutor(registry).execute_many(
        [
            ToolCall(id="safe-1", name="safe", arguments={}),
            ToolCall(id="safe-2", name="safe", arguments={}),
            ToolCall(id="serial", name="serial", arguments={}),
            ToolCall(id="safe-3", name="safe", arguments={}),
            ToolCall(id="safe-4", name="safe", arguments={}),
        ],
        make_execution_config(allowed_tools=["*"]),
    )

    assert events.index("end:safe-1") < events.index("start:serial")
    assert events.index("end:safe-2") < events.index("start:serial")
    assert events.index("end:serial") < events.index("start:safe-3")
    assert events.index("end:serial") < events.index("start:safe-4")
    assert [result["data"]["id"] for result in results] == [
        "safe-1",
        "safe-2",
        "serial",
        "safe-3",
        "safe-4",
    ]


@pytest.mark.asyncio
async def test_batch_starts_each_call_before_later_calls_are_known() -> None:
    registry = ToolRegistry()
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        if context.tool_call_id == "call-1":
            first_started.set()
            await release_first.wait()
        return tool_success({"id": context.tool_call_id})

    registry.register("slow", "Slow tool for testing.", {"type": "object"}, handler)
    batch = ToolExecutor(registry).start_batch(make_execution_config(allowed_tools=["*"]))

    batch.add(ToolCall(id="call-1", name="slow", arguments={}))
    await asyncio.wait_for(first_started.wait(), 1)
    batch.add(ToolCall(id="call-2", name="slow", arguments={}))
    release_first.set()

    assert await batch.results() == [
        tool_success({"id": "call-1"}),
        tool_success({"id": "call-2"}),
    ]


@pytest.mark.parametrize(
    ("following", "programmatic"),
    [("edit", False), ("read", True)],
)
@pytest.mark.asyncio
async def test_unknown_tool_does_not_split_parallel_safe_siblings(
    following: str, programmatic: bool
) -> None:
    registry = ToolRegistry()
    together = asyncio.Barrier(2)

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        await together.wait()
        return tool_success({"id": context.tool_call_id})

    # A missing Tool leaves a file change group open. A Python caller can
    # also overlap its own read with a write, regardless of submission order.
    for name in ("write", following):
        registry.register(name, "Parallel-safe tool for testing.", {"type": "object"}, handler)
    executor = ToolExecutor(registry, per_run_limit=3)

    async with asyncio.timeout(1):
        results = await executor.execute_many(
            [
                ToolCall(id="call-1", name="write", arguments={}),
                ToolCall(id="call-unknown", name="missing", arguments={}),
                ToolCall(id="call-2", name=following, arguments={}),
            ],
            make_execution_config(allowed_tools=["*"], programmatic=programmatic),
        )

    assert results[0] == tool_success({"id": "call-1"})
    assert results[1]["error"]["code"] == "tool_not_found"
    assert results[2] == tool_success({"id": "call-2"})


@pytest.mark.asyncio
async def test_semaphore_queues_overflow_with_lowered_limits() -> None:
    registry = ToolRegistry()
    active_count = 0
    max_active_count = 0

    async def queued_handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        nonlocal active_count, max_active_count
        active_count += 1
        max_active_count = max(max_active_count, active_count)
        await asyncio.sleep(0.01)
        active_count -= 1
        return tool_success({"id": context.tool_call_id})

    registry.register("queued", "Queued tool for testing.", {"type": "object"}, queued_handler)
    executor = ToolExecutor(registry, per_run_limit=1)

    results = await executor.execute_many(
        [
            ToolCall(id="call-1", name="queued", arguments={}),
            ToolCall(id="call-2", name="queued", arguments={}),
            ToolCall(id="call-3", name="queued", arguments={}),
        ],
        make_execution_config(allowed_tools=["*"]),
    )

    assert max_active_count == 1
    assert results == [
        tool_success({"id": "call-1"}),
        tool_success({"id": "call-2"}),
        tool_success({"id": "call-3"}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("second_owner", [False, True], ids=["one-owner", "two-owners"])
async def test_500_calls_to_a_blocked_extension_leave_another_chat_free(second_owner: bool) -> None:
    loop = asyncio.get_running_loop()
    batch_sizes = {"first": 500}
    if second_owner:
        batch_sizes["second"] = 4
    all_dispatched = asyncio.Event()
    owners_full = asyncio.Event()
    release = threading.Event()
    started = dict.fromkeys(batch_sizes, 0)
    dispatched = 0

    class ObservedRegistry(ToolRegistry):
        @override
        async def dispatch(self, context, arguments, allowed_tools=None):
            nonlocal dispatched
            if context.tool_name in batch_sizes:
                # ToolExecutor has admitted this call to its batch before dispatch.
                dispatched += 1
                if dispatched == sum(batch_sizes.values()):
                    all_dispatched.set()
            return await super().dispatch(context, arguments, allowed_tools)

    registry = ObservedRegistry()

    def entered(name: str) -> None:
        started[name] += 1
        if all(count == 4 for count in started.values()):
            owners_full.set()

    def blocked(context: ToolContext, arguments: JsonObject) -> JsonObject:
        loop.call_soon_threadsafe(entered, context.tool_name)
        release.wait()
        return tool_success({})

    def finish(context: ToolContext, _arguments: JsonObject) -> JsonObject:
        return tool_success({"tool": context.tool_name})

    registry.register("healthy", "Answer.", {"type": "object"}, finish, extension="healthy")
    registry.register("builtin", "Answer.", {"type": "object"}, offload_tool_handler(finish))
    batches = []
    for owner, size in batch_sizes.items():
        registry.register(
            owner,
            "Wait.",
            {"type": "object"},
            blocked,
            extension=owner,
        )
        batch = ToolExecutor(registry).start_batch(
            make_execution_config(allowed_tools=["*"], session_id=owner, run_id=owner)
        )
        batches.append(batch)
        for i in range(size):
            batch.add(ToolCall(id=str(i), name=owner, arguments={}))
    try:
        async with asyncio.timeout(5):
            await all_dispatched.wait()
            await owners_full.wait()
            independent = await ToolExecutor(registry).execute_many(
                [ToolCall(id=name, name=name, arguments={}) for name in ("healthy", "builtin")],
                make_execution_config(allowed_tools=["*"], session_id="other", run_id="other-run"),
            )
            assert independent == [tool_success({"tool": name}) for name in ("healthy", "builtin")]
            assert started == dict.fromkeys(batch_sizes, 4)
            assert batch_sizes["first"] - started["first"] == 496
    finally:
        release.set()
        results = await asyncio.gather(*(batch.results() for batch in batches))
    assert started == batch_sizes and all(result["ok"] for group in results for result in group)


@pytest.mark.asyncio
async def test_coordinator_wait_does_not_hold_child_execution_capacity() -> None:
    registry = ToolRegistry()
    children: list[str] = []
    config = make_execution_config(allowed_tools=["*"])
    executor = ToolExecutor(registry, per_run_limit=1)

    async def coordinator(context: ToolContext, _arguments: JsonObject) -> JsonObject:
        return (
            await executor.execute_many([ToolCall(id="child", name="leaf", arguments={})], config)
        )[0]

    def leaf(context: ToolContext, _arguments: JsonObject) -> JsonObject:
        children.append(context.tool_call_id)
        return tool_success({})

    registry.register(
        "coordinator",
        "Wait for child",
        {"type": "object"},
        coordinator,
    )
    registry.register("leaf", "Child work", {"type": "object"}, leaf)
    results = await asyncio.wait_for(
        executor.execute_many([ToolCall(id="parent", name="coordinator", arguments={})], config), 2
    )
    assert children == ["child"]
    assert results == [tool_success({})]


@pytest.mark.asyncio
async def test_default_capacity_runs_500_tools_before_queueing_overflow() -> None:
    registry = ToolRegistry()
    admitted = asyncio.Event()
    release = asyncio.Event()
    count = 0

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        nonlocal count
        count += 1
        if count == 500:
            admitted.set()
        await release.wait()
        return tool_success({})

    registry.register("capacity", "Capacity test", {"type": "object"}, handler)
    executor = ToolExecutor(registry)
    task = asyncio.create_task(
        executor.execute_many(
            [ToolCall(id=f"call-{index}", name="capacity", arguments={}) for index in range(501)],
            make_execution_config(allowed_tools=["*"]),
        )
    )
    try:
        await asyncio.wait_for(admitted.wait(), 3)
        await asyncio.sleep(0)
        assert count == 500
    finally:
        release.set()
        await task
    assert count == 501


@pytest.mark.asyncio
async def test_handler_owned_approval_rechecks_live_tool_denial(tmp_path: Path) -> None:
    from core.permissions import ApprovalRequirement
    from tests.core.tools.tools_test_support import dispatch_as_executor, make_context

    registry = ToolRegistry()
    waiting, release = asyncio.Event(), asyncio.Event()
    denied, effects = False, []

    async def approval(context, reason, requirements, arguments, cwd):
        waiting.set()
        await release.wait()
        return True

    async def handler(context, arguments):
        await context.request_approval(
            "review", [ApprovalRequirement.review("x")], arguments=arguments
        )
        await context.revalidate_permissions()
        effects.append(True)
        return tool_success({})

    registry.register("probe", "Probe.", {"type": "object"}, handler)
    context = make_context(
        "probe",
        cwd=tmp_path,
        approval_hook=approval,
        tool_denial_resolver=lambda _name: "No longer allowed" if denied else None,
    )
    task = asyncio.create_task(dispatch_as_executor(registry, context, {}))
    await waiting.wait()
    denied = True
    release.set()
    result = await task
    assert result["error"]["code"] == "tool_not_allowed"
    assert not effects
