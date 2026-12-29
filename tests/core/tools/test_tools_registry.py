"""Tools: registration, catalog listings, Provider definitions, readiness and dispatch."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, override

import pytest

from core.computers.ssh import SshDirectory
from core.extensions import _callbacks as callback_module
from core.secrets import KeyFileProtection, SecretStore
from core.secrets.agent_secrets import AgentSecrets, SourceBinding
from core.tools import (
    DuplicateToolError,
    Tool,
    ToolContext,
    ToolDefinitionProfile,
    ToolDefinitionProfileContext,
    ToolDisplay,
    ToolNotAllowedError,
    ToolRegistry,
    model_names,
    tool_success,
    tool_summary,
)
from core.tools import _tool_readiness as readiness_module
from core.tools import _tool_workers as worker_module
from core.tools.tools import offload_tool_handler
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools
from tests.core.secrets.secrets_test_support import data_directory
from tests.core.secrets.test_agent_secrets import TOTP_SEED, Clock, FakeSource
from tests.core.tools.tools_test_support import (
    READ_FILE_SCHEMA,
    JsonObject,
    changing_catalog,
    dispatch_as_executor,
    make_context,
    read_file_handler,
    register_read_file,
)

WRITE_FILE_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string"},
        "content": {"type": "string"},
    },
    "required": ["path", "content"],
    "additionalProperties": False,
}


async def write_file_handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
    return tool_success(
        {
            "written": arguments["path"],
            "bytes": len(arguments["content"]),
            "workspace": str(context.workspace),
        }
    )


def register_write_file(registry: ToolRegistry) -> Tool:
    return registry.register(
        name="write_file",
        description="Write UTF-8 text to a workspace file.",
        parameters=WRITE_FILE_SCHEMA,
        handler=write_file_handler,
    )


def _file_tools() -> ToolRegistry:
    registry = ToolRegistry()
    register_write_file(registry)
    register_read_file(registry)
    return registry


# --- Registration ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("declaration", "message"),
    [
        ({"name": ""}, "Tool name is required"),
        ({"name": "1tool"}, "Tool name must start with a letter"),
        ({"name": "tool-name"}, "Tool name must start with a letter"),
        ({"description": ""}, "Tool description is required"),
        ({"parameters": []}, "Tool parameters must be a JSON Schema object"),
        ({"handler": None}, "Tool handler must be callable"),
        ({"display": object()}, "Tool display must be a ToolDisplay instance"),
        ({"ready": "nope"}, "Tool ready predicate must be callable"),
        ({"announce_changes": "description"}, "announce_changes must be a list"),
        ({"announce_changes": ["parameters."]}, "announce_changes entries must be"),
        ({"summary": "  "}, "Tool summary must be a non-empty string or None"),
        ({"summary": "x" * 201}, "Tool summary must be at most 200 characters"),
        ({"activation": "mystery"}, "Unsupported Tool activation: mystery"),
        ({"activation": "follows"}, "A followed Tool requires activation_source"),
        (
            {"activation": "follows", "activation_source": ("read", "read")},
            "activation_source must name distinct Tools",
        ),
        ({"activation_source": "read"}, "activation_source is only valid for a followed Tool"),
        ({"legacy_opt_in": "true"}, "legacy_opt_in must be a boolean"),
        (
            {"family": "extension:weather:missing"},
            "Tool family is not registered: extension:weather:missing",
        ),
    ],
)
def test_registration_rejects_an_invalid_declaration(
    declaration: dict[str, Any], message: str
) -> None:
    registry = ToolRegistry()

    with pytest.raises(ValueError, match=message):
        registry.register(
            **{
                "name": "read_file",
                "description": "Read a file.",
                "parameters": READ_FILE_SCHEMA,
                "handler": read_file_handler,
                **declaration,
            }
        )

    assert registry.list_tools() == []


def test_duplicate_name_raises() -> None:
    registry = ToolRegistry()
    register_read_file(registry)

    with pytest.raises(DuplicateToolError, match="read_file"):
        register_read_file(registry)


@pytest.mark.parametrize("error", [RuntimeError, SystemExit, asyncio.CancelledError])
def test_change_listeners_hear_every_change_and_never_fail_it(
    caplog: pytest.LogCaptureFixture, error: type[BaseException]
) -> None:
    registry = ToolRegistry()
    seen: list[list[str]] = []

    def failing() -> None:
        raise error("listener broke")

    registry.add_change_listener(failing)
    remove = registry.add_change_listener(
        lambda: seen.append([tool.name for tool in registry.list_tools(include_internal=True)])
    )
    with caplog.at_level(logging.ERROR):
        register_read_file(registry)
    # It runs inside the registering call, with the Tool already present.
    assert seen == [["read_file"]]
    assert "change listener failed" in caplog.text

    registry.unregister("read_file")
    assert seen == [["read_file"], []]
    remove()
    register_read_file(registry)
    assert len(seen) == 2


def test_name_the_model_sees_for_another_tool_is_reserved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_names, "_MODEL_NAMES", {"read_file": "host_read"})
    monkeypatch.setattr(model_names, "_REGISTRY_NAMES", {"host_read": "read_file"})
    registry = ToolRegistry()
    register_read_file(registry)
    extension_tool = Tool(
        name="host_read",
        description="Extension Tool",
        parameters=READ_FILE_SCHEMA,
        handler=read_file_handler,
    )

    with pytest.raises(DuplicateToolError, match="host_read"):
        registry.register("host_read", "Extension Tool", READ_FILE_SCHEMA, read_file_handler)
    with pytest.raises(DuplicateToolError, match="host_read"):
        registry.replace_owned_tools([], [extension_tool])


def test_registry_owns_family_labels() -> None:
    registry = ToolRegistry()
    family = registry.register_family(
        "extension:weather:forecast",
        "Weather Forecast",
        extension="weather",
    )

    tool = registry.register(
        "weather_today",
        "Read today's forecast.",
        READ_FILE_SCHEMA,
        read_file_handler,
        family=family.id,
        extension="weather",
    )

    assert tool.family == "extension:weather:forecast"
    assert tool.family_label == "Weather Forecast"
    assert registry.get_family(family.id) == family


def test_registry_never_unregisters_builtin_family_metadata() -> None:
    registry = ToolRegistry()

    registry.unregister_family("files")

    assert registry.get_family("files").label == "Files"


# --- Listings and Provider definitions ------------------------------------------


@pytest.mark.parametrize(
    ("allowed_tools", "names"),
    [
        pytest.param(None, ["read_file", "write_file"], id="no-allowlist"),
        pytest.param(["*"], ["read_file", "write_file"], id="wildcard"),
        pytest.param([], [], id="empty"),
        pytest.param(["write_file"], ["write_file"], id="explicit"),
        pytest.param(["missing_tool"], [], id="unknown-name"),
    ],
)
def test_allowlist_selects_the_listed_and_offered_tools(
    allowed_tools: list[str] | None, names: list[str]
) -> None:
    registry = _file_tools()

    assert [tool.name for tool in registry.list_tools(allowed_tools)] == names
    assert [
        definition["name"] for definition in registry.provider_definitions(allowed_tools)
    ] == names
    assert [definition["name"] for definition in registry.prompt_definitions(allowed_tools)] == (
        names
    )


def test_definitions_expose_only_copies_of_name_description_and_schema() -> None:
    registry = ToolRegistry()
    parameters = {**READ_FILE_SCHEMA}
    registry.register(
        name="read_file",
        description="Read a UTF-8 text file from the workspace.",
        parameters=parameters,
        handler=read_file_handler,
        display=ToolDisplay(summary_fields=("path",)),
    )
    parameters["type"] = "array"

    definitions = registry.provider_definitions(["read_file"])
    definitions[0]["parameters"]["type"] = "array"

    assert registry.provider_definitions(["read_file"]) == [
        {
            "name": "read_file",
            "description": "Read a UTF-8 text file from the workspace.",
            "parameters": READ_FILE_SCHEMA,
        }
    ]
    assert registry.prompt_definitions(["read_file"]) == [
        {"name": "read_file", "description": "Read a UTF-8 text file from the workspace."}
    ]


@pytest.mark.parametrize(
    ("summary", "description", "expected"),
    [
        pytest.param(
            "Read one file.", "Read a file. Long details.", "Read one file.", id="declared"
        ),
        pytest.param(None, "Read a file. Long details.", "Read a file.", id="first-sentence"),
        pytest.param(None, "Read a file\nwith details.", "Read a file", id="first-line"),
        pytest.param(None, "Read  a\tfile v1.2 fast", "Read a file v1.2 fast", id="whole"),
        pytest.param(None, "word " * 60, ("word " * 40)[:199] + "…", id="capped"),
    ],
)
def test_summary_lists_a_tool_by_its_declared_text_or_first_sentence(
    summary: str | None, description: str, expected: str
) -> None:
    registry = ToolRegistry()
    tool = registry.register(
        name="read_file",
        description=description,
        parameters=READ_FILE_SCHEMA,
        handler=read_file_handler,
        summary=summary,
    )

    assert tool_summary(tool) == expected
    # A resolved description (Definition Profile) summarizes like the registered one.
    assert tool_summary(tool, description) == expected


def test_configuration_profile_is_stable_and_shared_by_provider_and_prompt() -> None:
    registry = ToolRegistry()

    def resolve(context: ToolDefinitionProfileContext) -> ToolDefinitionProfile | None:
        if context.agent_id != "agent-1":
            return None
        return ToolDefinitionProfile(
            key=f"agent:{context.agent_id}:readme-only",
            description="Read this Agent's README file.",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string", "enum": ["README.md"]}},
                "required": ["path"],
                "additionalProperties": False,
            },
        )

    registry.register(
        name="read_file",
        description="Read a UTF-8 text file from the workspace.",
        parameters=READ_FILE_SCHEMA,
        handler=read_file_handler,
        definition_profile_resolver=resolve,
    )
    context = ToolDefinitionProfileContext(agent_id="agent-1")
    hidden = ToolDefinitionProfileContext(agent_id="agent-2")

    first = registry.provider_definitions(["read_file"], profile_context=context)
    second = registry.provider_definitions(["read_file"], profile_context=context)
    prompt = registry.prompt_definitions(["read_file"], profile_context=context)

    assert first == second
    assert first[0]["parameters"]["properties"]["path"]["enum"] == ["README.md"]
    assert prompt == [{"name": "read_file", "description": "Read this Agent's README file."}]
    first[0]["parameters"]["properties"]["path"]["enum"].append("SECRET.md")
    assert registry.provider_definitions(["read_file"], profile_context=context)[0]["parameters"][
        "properties"
    ]["path"]["enum"] == ["README.md"]
    assert registry.provider_definitions(["read_file"], profile_context=hidden) == []
    assert registry.prompt_definitions(["read_file"], profile_context=hidden) == []


@pytest.mark.asyncio
async def test_retired_profile_lookup_cannot_publish_a_definition_for_its_replacement() -> None:
    registry = ToolRegistry()
    profile_context = ToolDefinitionProfileContext(agent_id="default")
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()

    def old_profile(_context: ToolDefinitionProfileContext) -> ToolDefinitionProfile:
        loop.call_soon_threadsafe(entered.set)
        if not release.wait(2):
            raise TimeoutError("retired profile lookup was not released")
        return ToolDefinitionProfile(
            key="default", description="Previous description", parameters=READ_FILE_SCHEMA
        )

    def new_profile(context: ToolDefinitionProfileContext) -> ToolDefinitionProfile:
        return ToolDefinitionProfile(
            key=context.agent_id, description="New description", parameters=READ_FILE_SCHEMA
        )

    registry.register(
        "read_file",
        "Read",
        READ_FILE_SCHEMA,
        read_file_handler,
        definition_profile_resolver=old_profile,
    )
    old = asyncio.create_task(registry.provider_definitions_async(profile_context=profile_context))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        registry.unregister("read_file")
        registry.register(
            "read_file",
            "Read",
            READ_FILE_SCHEMA,
            read_file_handler,
            definition_profile_resolver=new_profile,
        )
        current = await asyncio.wait_for(
            registry.prompt_definitions_async(
                profile_context=ToolDefinitionProfileContext(agent_id="other")
            ),
            timeout=1,
        )
        assert current == [{"name": "read_file", "description": "New description"}]
    finally:
        release.set()
        retired = await old
    assert retired == []
    assert await registry.prompt_definitions_async(profile_context=profile_context) == current


def test_session_scoped_tool_is_offered_only_with_its_grant() -> None:
    registry = ToolRegistry()
    register_read_file(registry)
    registry.register(
        name="inbox",
        description="Read this Session's inbox.",
        parameters={"type": "object"},
        handler=read_file_handler,
        session_scoped=True,
    )

    assert [definition["name"] for definition in registry.provider_definitions(["*"])] == [
        "read_file"
    ]
    assert registry.prompt_definitions([]) == []
    assert [
        definition["name"]
        for definition in registry.provider_definitions([], session_grants=["inbox"])
    ] == ["inbox"]
    assert [
        definition["name"]
        for definition in registry.prompt_definitions([], session_grants=["inbox"])
    ] == ["inbox"]
    assert [tool.name for tool in registry.list_tools()] == ["inbox", "read_file"]
    assert [tool.name for tool in registry.list_tools(include_session_scoped=False)] == [
        "read_file"
    ]


# --- Readiness ------------------------------------------------------------------


def test_readiness_is_evaluated_live_for_offered_tools_only() -> None:
    registry = ToolRegistry()
    token = {"value": ""}
    registry.register(
        name="gated",
        description="A gated tool.",
        parameters={"type": "object"},
        handler=read_file_handler,
        ready=lambda: bool(token["value"]),
    )
    register_read_file(registry)

    # A not-ready Tool stays in a plain listing but leaves every offered surface.
    assert [tool.name for tool in registry.list_tools()] == ["gated", "read_file"]
    assert [tool.name for tool in registry.list_tools(ready_only=True)] == ["read_file"]
    assert registry.provider_definitions(["gated"]) == []
    assert registry.prompt_definitions(["gated"]) == []

    token["value"] = "present"

    assert [tool.name for tool in registry.list_tools(ready_only=True)] == ["gated", "read_file"]
    assert [definition["name"] for definition in registry.provider_definitions(["gated"])] == [
        "gated"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", [False, True])
async def test_current_catalog_observes_a_change_during_a_previous_read(initial: bool) -> None:
    async with changing_catalog(initial=initial) as registry:
        offered = await registry.provider_definitions_async()
        assert [entry["name"] for entry in offered] == (
            ["z_gate"] if initial else ["a_gate", "z_gate"]
        )


@pytest.mark.parametrize("observer", ["sync", "sync_on_loop", "async"])
@pytest.mark.parametrize(
    ("start", "finish", "visible"),
    [(0.010, 0.020, True), (0.010, 0.065, False), (0.065, 0.070, False)],
)
def test_catalog_deadline_measures_worker_completion_instead_of_delivery(
    monkeypatch: pytest.MonkeyPatch, observer: str, start: float, finish: float, visible: bool
) -> None:
    now = 0.0
    calls = 0
    registry = ToolRegistry()

    def ready() -> bool:
        nonlocal now, calls
        calls += 1
        now = finish
        return True

    def submit[T](_owner: str, check: Callable[[], T]) -> Future[T]:
        future: Future[T] = Future()

        def worker() -> None:
            nonlocal now
            now = start
            measured = check()
            now = 0.090
            future.set_result(measured)

        if observer == "async":
            asyncio.get_running_loop().call_soon(worker)
        else:
            worker()
        return future

    monkeypatch.setattr(readiness_module, "monotonic", lambda: now)
    monkeypatch.setattr(readiness_module, "_READINESS_TIMEOUT", 0.025)
    monkeypatch.setattr(callback_module, "submit_extension_observation", submit)
    tool = registry.register(
        "gate", "Gated Tool", READ_FILE_SCHEMA, read_file_handler, extension="test", ready=ready
    )

    async def on_loop() -> list[Tool]:
        if observer == "sync_on_loop":
            return registry.list_tools(ready_only=True)
        return await registry.list_ready_tools()

    listed = registry.list_tools(ready_only=True) if observer == "sync" else asyncio.run(on_loop())
    assert listed == ([tool] if visible else [])
    assert calls == int(start < 0.025)


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["previous_read", "earlier_tool"])
async def test_catalog_uses_one_deadline_for_all_tools_and_rechecks(
    monkeypatch: pytest.MonkeyPatch,
    first: str,
) -> None:
    now = 0.0
    registry = ToolRegistry()
    finish_first: list[Callable[[], None]] = []
    submissions = 0

    def submit[T](_owner: str, check: Callable[[], T]) -> Future[T]:
        nonlocal submissions
        future: Future[T] = Future()
        submissions += 1

        def finish(at: float) -> None:
            nonlocal now
            now = at
            future.set_result(check())

        if submissions == 1 and first == "previous_read":
            finish_first.append(lambda: finish(0.019))
        elif submissions == 1:
            finish(0.019)
        else:
            finish(0.030)
        return future

    monkeypatch.setattr(readiness_module, "monotonic", lambda: now)
    monkeypatch.setattr(readiness_module, "_READINESS_TIMEOUT", 0.025)
    monkeypatch.setattr(callback_module, "submit_extension_observation", submit)
    tool = registry.register(
        "gate",
        "Gated Tool",
        READ_FILE_SCHEMA,
        read_file_handler,
        extension="test",
        ready=lambda: True,
    )

    expected = [tool]
    if first == "previous_read":
        assert registry.list_tools(ready_only=True) == []
        now = 0.001
        # This caller joins the earlier observation, which finishes before its 0.026 deadline.
        check = asyncio.create_task(readiness_module.tool_is_ready_async(tool, fresh=True))
        asyncio.get_running_loop().call_soon(finish_first[0])
        assert not await check
    else:
        for name in ("later", "tail"):
            expected.append(
                registry.register(
                    name,
                    "Later Tool",
                    READ_FILE_SCHEMA,
                    read_file_handler,
                    extension="test",
                    ready=lambda: True,
                )
            )
        always = registry.register("ungated", "Ungated Tool", READ_FILE_SCHEMA, read_file_handler)
        expected.append(always)
        # The second submission at 0.019 takes us past the shared 0.025 deadline.
        # The third predicate must not even be submitted. Ungated Tools stay visible.
        assert await registry.list_ready_tools() == [tool, always]
    assert submissions == 2
    # A later, independent caller has its own budget.
    assert await registry.list_ready_tools() == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("joined", "queued", "collections", "timing", "visible"),
    [
        (False, 0.2, (1.486,), "waiting", ["first", "second"]),
        (False, 0.1, (1.8,), "reading_deadline", ["first", "second"]),
        (False, 0.2, (1.486,), "worker_during_gc", ["first", "second"]),
        (True, 0.2, (1.486,), "waiting", ["first", "second"]),
        (True, 0.995, (1.486,), "waiting", ["second"]),  # Only the older check expired before GC.
        (False, 1.1, (1.486,), "waiting", []),  # The entire catalog expired before GC.
        (False, 0.2, (1.5, 1.5), "waiting", []),  # Compensation is capped across all pauses.
        (False, 0.2, (3.0,), "worker_during_gc", []),  # The same cap applies during collection.
    ],
)
async def test_only_gc_pauses_inside_the_catalog_budget_delay_its_timeout(
    monkeypatch: pytest.MonkeyPatch,
    joined: bool,
    queued: float,
    collections: tuple[float, ...],
    timing: str,
    visible: list[str],
) -> None:
    now = -0.010
    callbacks: list[Callable[[str, object], None]] = []
    pending: list[Callable[[], None]] = []
    calls: list[str] = []
    registry = ToolRegistry()
    pause_on_read = False

    def submit[T](_owner: str, check: Callable[[], T]) -> Future[T]:
        nonlocal pause_on_read
        future: Future[T] = Future()
        pending.append(lambda: future.set_result(check()))
        pause_on_read = timing == "reading_deadline" and now == 0.0
        return future

    def collect() -> None:
        nonlocal now
        now = queued
        for duration in collections:
            callbacks[0]("start", {})
            now += duration
            if timing == "worker_during_gc":
                # A finalizer releases the GIL before the stop callback.
                pending.pop(0)()
            callbacks[0]("stop", {})

    def clock() -> float:
        nonlocal pause_on_read
        if pause_on_read:
            pause_on_read = False
            collect()
            return queued  # Time just before collection interrupted the read.
        return now

    def loop_time() -> float:
        return 100.0 + now  # The loop can have a different clock origin.

    def timeout_at(when: float) -> nullcontext[None]:
        if now:
            assert when - loop_time() == pytest.approx(1.0 - queued)
        return nullcontext()

    async def wait(_waiting: object) -> None:
        if not now:
            collect()
            raise TimeoutError
        # A previously expired worker may still be in the queue.
        pending.pop()()

    monkeypatch.setattr(readiness_module, "monotonic", clock)
    monkeypatch.setattr(readiness_module, "gc", SimpleNamespace(callbacks=callbacks))
    monkeypatch.setattr(
        readiness_module,
        "asyncio",
        SimpleNamespace(
            get_running_loop=lambda: SimpleNamespace(time=loop_time),
            timeout_at=timeout_at,
            wait=wait,
            gather=asyncio.gather,
            wrap_future=asyncio.wrap_future,
        ),
    )
    monkeypatch.setattr(callback_module, "submit_extension_observation", submit)
    for name in ("first", "second"):

        def ready(name: str = name) -> bool:
            calls.append(name)
            return True

        tool = registry.register(
            name,
            "Gated Tool",
            READ_FILE_SCHEMA,
            read_file_handler,
            extension="test",
            ready=ready,
        )
        if name == "first" and joined:
            # Start a single-Tool observation 10 ms before the catalog read.
            assert not readiness_module.tool_is_ready(tool)

    now = 0.0
    listed = await registry.list_ready_tools()
    assert not callbacks
    for finish in pending:
        finish()
    assert calls == visible
    assert [tool.name for tool in listed] == calls


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["unregister", "replace"])
async def test_retiring_a_queued_extension_predicate_prevents_it_from_starting(
    monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    registry = ToolRegistry()
    loop = asyncio.get_running_loop()
    release = threading.Event()
    old_invoked = threading.Event()
    entered = [asyncio.Event() for _ in range(4)]
    monkeypatch.setattr(readiness_module, "_READINESS_TIMEOUT", 5)
    for index, event in enumerate(entered):

        def busy(entered: asyncio.Event = event) -> bool:
            loop.call_soon_threadsafe(entered.set)
            return release.wait(5)

        registry.register(
            f"gate_{index}",
            "Busy",
            READ_FILE_SCHEMA,
            read_file_handler,
            extension="test_slots",
            ready=busy,
        )

    def retired() -> bool:
        old_invoked.set()
        return True

    old = registry.register(
        "z_gate", "Old", READ_FILE_SCHEMA, read_file_handler, extension="test_slots", ready=retired
    )
    previous_catalog = asyncio.create_task(registry.list_ready_tools())
    try:
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in entered)), timeout=2)
        if mutation == "unregister":
            registry.unregister(old.name)
            new = registry.register(
                old.name,
                "New",
                READ_FILE_SCHEMA,
                read_file_handler,
                extension="test_slots",
                ready=lambda: True,
            )
        else:
            new = replace(old, ready=lambda: True)
            registry.replace_owned_tools([old], [new])
    finally:
        release.set()

    assert old not in await previous_catalog
    assert await registry.list_ready_tools([new.name]) == [new]
    assert not old_invoked.is_set()


def test_registry_changes_during_a_listing_leave_that_listing_intact() -> None:
    # Prompt assembly lists Tools on a worker thread while the loop registers
    # Extension and MCP Tools; a readiness check that changes the registry
    # stands in for that overlap deterministically.
    registry = _file_tools()

    def change_registry() -> bool:
        registry.register(
            name="late_tool",
            description="Registered during a listing.",
            parameters={"type": "object"},
            handler=read_file_handler,
        )
        registry.unregister("write_file")
        return True

    registry.register(
        name="a_gate",
        description="Changes the registry while it is listed.",
        parameters={"type": "object"},
        handler=read_file_handler,
        ready=change_registry,
    )

    listed = [definition["name"] for definition in registry.prompt_definitions()]

    assert listed == ["a_gate", "read_file", "write_file"]
    assert [tool.name for tool in registry.list_tools()] == ["a_gate", "late_tool", "read_file"]


@pytest.mark.parametrize("failure", [RuntimeError, SystemExit, asyncio.CancelledError])
def test_raising_readiness_predicate_counts_as_not_ready_and_warns(
    caplog: pytest.LogCaptureFixture, failure: type[BaseException]
) -> None:
    registry = ToolRegistry()
    register_read_file(registry)

    def boom() -> bool:
        raise failure("predicate exploded")

    registry.register(
        name="gated",
        description="A gated tool.",
        parameters={"type": "object"},
        handler=read_file_handler,
        ready=boom,
        extension="gated",
    )

    with caplog.at_level(logging.WARNING):
        assert [tool["name"] for tool in registry.prompt_definitions()] == ["read_file"]

    assert any("readiness predicate raised" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("retryable", [False, True])
def test_dispatch_of_not_ready_tool_returns_envelope_without_running_handler(
    retryable: bool,
) -> None:
    registry = ToolRegistry()
    called: list[bool] = []

    def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        called.append(True)
        return tool_success({})

    registry.register(
        name="gated",
        description="A gated tool.",
        parameters={"type": "object"},
        handler=handler,
        ready=lambda: False,
        readiness_hint="test-owned-hint",
        readiness_retryable=retryable,
    )

    result = asyncio.run(registry.dispatch(make_context("gated"), {}))

    assert result["ok"] is False
    assert result["error"]["code"] == "tool_not_ready"
    assert result["error"]["message"] == "test-owned-hint"
    # Transient only when the Tool says a retry can succeed.
    assert result["error"]["retryable"] is retryable
    assert called == []


# --- Dispatch -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ssh_dispatch_refuses_local_tool_even_with_an_explicit_grant() -> None:
    registry = ToolRegistry()
    registry.register(
        "local_reader",
        "Read a server file.",
        READ_FILE_SCHEMA,
        read_file_handler,
        constraints=("local_working_directory",),
    )
    context = make_context("local_reader", ssh_directory=SshDirectory("target", "/repo"))
    with pytest.raises(
        ToolNotAllowedError, match="local_reader is unavailable in an SSH working directory"
    ):
        await registry.dispatch(context, {"path": "anything"}, ["local_reader"])


@pytest.mark.asyncio
async def test_dispatch_runs_sync_handlers_on_the_loop_and_awaits_async_handlers() -> None:
    registry = _file_tools()
    loop_thread_id = threading.get_ident()
    seen_thread_ids: list[int] = []

    def sync_handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        seen_thread_ids.append(threading.get_ident())
        return read_file_handler(context, arguments)

    registry.register("sync_read", "Read on the loop thread.", READ_FILE_SCHEMA, sync_handler)

    read = await registry.dispatch(make_context("sync_read"), {"path": "SOUL.md"}, ["*"])
    written = await registry.dispatch(
        make_context("write_file"), {"path": "SOUL.md", "content": "hello"}, ["write_file"]
    )

    assert read == tool_success({"content": "read SOUL.md", "tool_call_id": "call_1"})
    assert seen_thread_ids == [loop_thread_id]
    assert written == tool_success({"written": "SOUL.md", "bytes": 5, "workspace": "workspace"})


@pytest.mark.asyncio
async def test_internal_tool_dispatch_ignores_empty_allowlist() -> None:
    registry = ToolRegistry()
    registry.register(
        "internal_tool",
        "Internal tool for testing.",
        {"type": "object"},
        lambda _context, _arguments: tool_success({"called": True}),
        internal=True,
    )

    result = await registry.dispatch(make_context("internal_tool"), {}, [])

    assert result == tool_success({"called": True})


@pytest.mark.asyncio
async def test_domain_argument_repair_precedes_schema_and_preserves_input() -> None:
    calls: list[Any] = []

    def repair(arguments: JsonObject) -> Any:
        calls.append("repair")
        return arguments.pop("fetch")

    def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        calls.append(arguments)
        return tool_success({})

    registry = ToolRegistry()
    registry.register(
        "fixture",
        "Fixture",
        {
            "type": "object",
            "properties": {"count": {"type": "integer", "minimum": 1}},
            "required": ["count"],
            "additionalProperties": False,
        },
        handler,
        argument_normalizer=repair,
    )
    context = make_context("fixture")
    original = {"fetch": {"count": "3.0"}}

    assert (await registry.dispatch(context, original, ["fixture"]))["ok"]
    assert calls == ["repair", {"count": 3}]
    assert original == {"fetch": {"count": "3.0"}}
    with pytest.raises(ValueError):
        await registry.dispatch(context, {"fetch": {"count": 0}}, ["fixture"])
    assert calls[-1] == "repair"
    with pytest.raises(ToolNotAllowedError):
        await registry.dispatch(context, original, [])
    assert calls == ["repair", {"count": 3}, "repair"]


@pytest.mark.asyncio
async def test_cancelled_extension_normalizer_keeps_its_worker_until_it_returns() -> None:
    registry = ToolRegistry()
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    effects: list[str] = []

    def repair(arguments):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return arguments

    async def handle(_context, _arguments):
        effects.append("ran")
        return tool_success({})

    registry.register(
        "probe",
        "Probe.",
        {"type": "object"},
        handle,
        extension="slow_repair",
        argument_normalizer=repair,
    )
    pending = asyncio.create_task(registry.dispatch(make_context("probe"), {}))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pending, 1)
        refused = await asyncio.wait_for(registry.dispatch(make_context("probe"), {}), 1)
        assert refused["error"]["code"] == "tool_not_ready"
    finally:
        release.set()
        await callback_module.wait_for_extension_callbacks("slow_repair")
    assert effects == []
    assert (await registry.dispatch(make_context("probe"), {}))["ok"]
    assert effects == ["ran"]


@pytest.mark.asyncio
async def test_reentrant_argument_normalization_keeps_its_existing_worker(monkeypatch) -> None:
    pools = OwnerWorkerPools[str](name="reentrant-repair", max_workers=1)
    monkeypatch.setattr(callback_module, "_EXTENSION_WORKERS", pools)
    registry = ToolRegistry()
    threads: list[int] = []

    def normalize(arguments):
        threads.append(threading.get_ident())
        return arguments

    async def handle(_context, arguments):
        return tool_success(arguments)

    registry.register(
        "nested",
        "Nested.",
        {"type": "object"},
        handle,
        extension="nested",
        argument_normalizer=normalize,
    )

    def dispatch_from_worker():
        threads.append(threading.get_ident())
        return asyncio.run(asyncio.wait_for(registry.dispatch(make_context("nested"), {}), 1))

    result = await callback_module.invoke_extension_handler(
        dispatch_from_worker, extension_name="nested"
    )
    assert result["ok"]
    assert len(threads) == 2 and threads[0] == threads[1]


@pytest.mark.asyncio
async def test_secret_references_become_values_only_in_declared_sinks(tmp_path: Path) -> None:
    received: list[JsonObject] = []

    def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        received.append(arguments)
        return tool_success({})

    store = SecretStore(
        data_directory(tmp_path),
        protections=(KeyFileProtection(directories=(tmp_path / "keys",)),),
    )
    secrets = AgentSecrets(store, clock=lambda: datetime.now(UTC))
    secrets.create(
        name="api",
        kind="token",
        values={"value": "sk-1234567890"},
        actor="user",
        agents=["agent-1"],
    )
    registry = ToolRegistry()
    registry.set_secrets(secrets)
    registry.register(
        "fixture",
        "Fixture",
        {
            "type": "object",
            "properties": {"content": {"type": "string"}, "path": {"type": "string"}},
            "additionalProperties": False,
        },
        handler,
        secret_sinks={"content": "files"},
    )
    arguments = {"content": "key={{secret:API}}", "path": "{{secret:API}}.txt"}

    result = await registry.dispatch(make_context("fixture"), arguments, ["fixture"])
    refused = await registry.dispatch(
        make_context("fixture", agent_id="other"), arguments, ["fixture"]
    )

    assert result["ok"] is True
    # Only the sink changes, and only on the handler's copy.
    assert received == [{"content": "key=sk-1234567890", "path": "{{secret:API}}.txt"}]
    assert arguments["content"] == "key={{secret:API}}"
    assert refused["ok"] is False and refused["error"]["code"] == "secret_unavailable"
    assert len(received) == 1


@pytest.mark.asyncio
async def test_stalled_secret_source_does_not_consume_another_tools_workers(tmp_path: Path) -> None:
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    class SlowSource(FakeSource):
        @override
        def resolve(self, reference: str, field_name: str) -> str:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return super().resolve(reference, field_name)

    slow, healthy = SlowSource({"value": "first"}), FakeSource({"value": "second"})
    healthy.name = "other"
    store = SecretStore(
        data_directory(tmp_path), protections=(KeyFileProtection(directories=(tmp_path / "keys",)),)
    )
    secrets = AgentSecrets(store, clock=Clock())
    secrets.replace_sources([slow, healthy])
    registry = ToolRegistry()
    registry.set_secrets(secrets)
    registry.register(
        "fixture",
        "Fixture",
        {"type": "object"},
        lambda context, arguments: tool_success({}),
        open_input_schema=True,
        secret_sinks={"content": "files"},
    )
    for name, source in (("primary", slow), ("secondary", healthy)):
        secrets.create(
            name=name,
            kind="token",
            values={},
            actor="user",
            agents=[make_context("fixture").agent_id],
            source=SourceBinding(source.name, "entry"),
            source_fields={"value": "value"},
        )
    blocked = [
        asyncio.create_task(
            registry.dispatch(make_context("fixture"), {"content": "{{secret:PRIMARY}}"})
        )
        for _ in range(worker_module.DEFAULT_TOOL_WORKER_LIMIT)
    ]
    try:
        async with asyncio.timeout(3):
            await entered.wait()
            result = await registry.dispatch(
                make_context("fixture"), {"content": "{{secret:SECONDARY}}"}
            )
            assert result["ok"]
    finally:
        release.set()
        await asyncio.gather(*blocked)


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True], ids=["immediate", "deferred"])
async def test_one_time_store_write_leaves_a_tool_worker_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deferred: bool
) -> None:
    store = SecretStore(
        data_directory(tmp_path), protections=(KeyFileProtection(directories=(tmp_path / "keys",)),)
    )
    secrets = AgentSecrets(store, clock=Clock())
    context = make_context("spend")
    secret = secrets.create(
        name="api",
        kind="token",
        values={"value": "grant"},
        actor="user",
        agents=[context.agent_id],
        lifetime="once",
        session_id=context.session_id,
    )
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    persist = store.update

    def blocked_write(*args: Any, **kwargs: Any) -> Any:
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return persist(*args, **kwargs)

    async def spend(context: ToolContext, arguments: JsonObject) -> JsonObject:
        if deferred:
            await context.commit_prepared_secrets()
        return tool_success({})

    def healthy(context: ToolContext, arguments: JsonObject) -> JsonObject:
        return tool_success({})

    # A single free general worker must still accept unrelated Tool work.
    monkeypatch.setattr(
        worker_module, "_TOOL_WORKERS", BoundedWorkerPool(name="test-tool", max_workers=1)
    )
    monkeypatch.setattr(store, "update", blocked_write)
    registry = ToolRegistry()
    registry.set_secrets(secrets)
    registry.register(
        "spend",
        "Spend",
        {"type": "object"},
        spend,
        open_input_schema=True,
        secret_sinks={"content": "files"},
        defer_secret_consumption=deferred,
    )
    registry.register("other", "Other", {"type": "object"}, offload_tool_handler(healthy))
    spending = asyncio.create_task(registry.dispatch(context, {"content": "{{secret:API}}"}))
    try:
        async with asyncio.timeout(3):
            await started.wait()
            assert (await registry.dispatch(make_context("other"), {}))["ok"]
    finally:
        release.set()
        result = await spending
    assert result["ok"] and secrets.get(secret.id) is None


@pytest.mark.asyncio
async def test_parallel_dispatch_spends_a_once_secret_in_only_one_call(tmp_path: Path) -> None:
    barrier = threading.Barrier(2, timeout=5)

    class Source(FakeSource):
        @override
        def resolve(self, reference: str, field_name: str) -> str:
            barrier.wait()
            return super().resolve(reference, field_name)

    source = Source({"value": "one-time-credential"})
    store = SecretStore(
        data_directory(tmp_path),
        protections=(KeyFileProtection(directories=(tmp_path / "keys",)),),
    )
    secrets = AgentSecrets(store, clock=lambda: datetime.now(UTC))
    secrets.replace_sources([source])
    context = make_context("fixture")
    secrets.create(
        name="api",
        kind="token",
        values={},
        actor="user",
        agents=[context.agent_id],
        lifetime="once",
        session_id=context.session_id,
        source=SourceBinding("vault", "entry"),
        source_fields={"value": "value"},
    )
    received: list[JsonObject] = []

    def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        received.append(arguments)
        return tool_success({})

    registry = ToolRegistry()
    registry.set_secrets(secrets)
    registry.register(
        "fixture",
        "Fixture",
        {"type": "object"},
        handler,
        open_input_schema=True,
        secret_sinks={"content": "files"},
    )
    results = await asyncio.gather(
        *(
            registry.dispatch(make_context("fixture"), {"content": "{{secret:API}}"})
            for _ in range(2)
        )
    )
    assert sum(result["ok"] for result in results) == 1
    assert len(received) == 1
    assert (
        next(result for result in results if not result["ok"])["error"]["code"]
        == "secret_unavailable"
    )


@pytest.mark.asyncio
async def test_deferred_once_secret_is_consumed_only_by_one_approved_call(tmp_path: Path) -> None:
    store = SecretStore(
        data_directory(tmp_path),
        protections=(KeyFileProtection(directories=(tmp_path / "keys",)),),
    )
    secrets = AgentSecrets(store, clock=lambda: datetime.now(UTC))
    secret = secrets.create(
        name="api",
        kind="text",
        values={"value": "one-time-credential"},
        actor="user",
        agents=["agent-1"],
        lifetime="once",
        session_id="session-1",
    )
    prepared = 0
    both_prepared, release = asyncio.Event(), asyncio.Event()
    effects: list[str] = []

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        nonlocal prepared
        assert context.public_arguments["content"] == "{{secret:API}}"
        assert arguments["content"] == "one-time-credential"
        prepared += 1
        if prepared == 2:
            both_prepared.set()
        await release.wait()
        await context.commit_prepared_secrets()
        effects.append(arguments["content"])
        return tool_success({})

    registry = ToolRegistry()
    registry.set_secrets(secrets)
    registry.register(
        "fixture",
        "Fixture",
        {"type": "object"},
        handler,
        open_input_schema=True,
        secret_sinks={"content": "terminal"},
        defer_secret_consumption=True,
    )
    tasks = [
        asyncio.create_task(
            dispatch_as_executor(registry, make_context("fixture"), {"content": "{{secret:API}}"})
        )
        for _ in range(2)
    ]
    await asyncio.wait_for(both_prepared.wait(), timeout=2)
    assert secrets.get(secret.id) is not None
    release.set()
    results = await asyncio.gather(*tasks)
    assert sum(result["ok"] for result in results) == 1
    assert (
        next(result for result in results if not result["ok"])["error"]["code"]
        == "secret_unavailable"
    )
    assert effects == ["one-time-credential"]
    assert secrets.get(secret.id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("dynamic", ["source", "totp"])
async def test_deferred_secret_rejects_changed_source_or_totp(tmp_path: Path, dynamic: str) -> None:
    store = SecretStore(
        data_directory(tmp_path), protections=(KeyFileProtection(directories=(tmp_path / "keys",)),)
    )
    clock = Clock()
    secrets = AgentSecrets(store, clock=clock)
    source = FakeSource({"value": "before-source-value"})
    secrets.replace_sources([source])
    common: dict[str, Any] = {
        "name": "api",
        "actor": "user",
        "agents": ["agent-1"],
        "lifetime": "once",
        "session_id": "session-1",
    }
    if dynamic == "source":
        secret = secrets.create(
            kind="text",
            values={},
            source=SourceBinding("vault", "entry"),
            source_fields={"value": "value"},
            **common,
        )
        reference = "{{secret:API}}"
    else:
        secret = secrets.create(
            kind="login", values={"password": "unused", "totp": TOTP_SEED}, **common
        )
        reference = "{{secret:API.totp}}"
    prepared, release = asyncio.Event(), asyncio.Event()
    effects: list[str] = []

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        prepared.set()
        await release.wait()
        await context.commit_prepared_secrets()
        effects.append(arguments["content"])
        return tool_success({})

    registry = ToolRegistry()
    registry.set_secrets(secrets)
    registry.register(
        "fixture",
        "Fixture",
        {"type": "object"},
        handler,
        open_input_schema=True,
        secret_sinks={"content": "terminal"},
        defer_secret_consumption=True,
    )
    task = asyncio.create_task(
        dispatch_as_executor(registry, make_context("fixture"), {"content": reference})
    )
    await prepared.wait()
    if dynamic == "source":
        source.values["value"] = "changed-source-value"
    else:
        clock.now += timedelta(seconds=30)
    release.set()
    result = await task
    assert result["error"]["code"] == "secret_unavailable"
    assert effects == [] and secrets.get(secret.id) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["source-refresh", "commit-admission"])
async def test_deferred_secret_stop_during_refresh_or_commit_admission_preserves_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    calls = 0

    class Source(FakeSource):
        @override
        def resolve(self, reference: str, field_name: str) -> str:
            nonlocal calls
            calls += 1
            if stage == "source-refresh" and calls == 2:
                loop.call_soon_threadsafe(started.set)
                assert release.wait(5)
            return super().resolve(reference, field_name)

    class Pool(BoundedWorkerPool):
        @override
        async def run_guarded(self, guard, function, *args, **kwargs):
            if stage == "commit-admission":
                started.set()
                await asyncio.to_thread(release.wait, 5)
            return await super().run_guarded(guard, function, *args, **kwargs)

    store = SecretStore(
        data_directory(tmp_path), protections=(KeyFileProtection(directories=(tmp_path / "keys",)),)
    )
    secrets = AgentSecrets(store, clock=lambda: datetime.now(UTC))
    monkeypatch.setattr(secrets, "_store_workers", Pool(name="approval-test", max_workers=1))
    secrets.replace_sources([Source({"value": "prepared-credential"})])
    secret = secrets.create(
        name="api",
        kind="text",
        values={},
        actor="user",
        agents=["agent-1"],
        lifetime="once",
        session_id="session-1",
        source=SourceBinding("vault", "entry"),
        source_fields={"value": "value"},
    )
    effects: list[str] = []

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        await context.commit_prepared_secrets()
        effects.append(arguments["content"])
        return tool_success({})

    registry = ToolRegistry()
    registry.set_secrets(secrets)
    registry.register(
        "fixture",
        "Fixture",
        {"type": "object"},
        handler,
        open_input_schema=True,
        secret_sinks={"content": "terminal"},
        defer_secret_consumption=True,
    )
    cancelled = False
    context = make_context("fixture", cancel_check_hook=lambda: cancelled)
    task = asyncio.create_task(
        dispatch_as_executor(registry, context, {"content": "{{secret:API}}"})
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        cancelled = True
    finally:
        release.set()
    result = await task
    assert result["error"]["code"] == "cancelled_by_user"
    assert not effects and secrets.get(secret.id) is not None


@pytest.mark.asyncio
async def test_waiting_extension_tools_leave_workers_for_other_owners_and_builtins() -> None:
    registry = ToolRegistry()
    release = threading.Event()
    first_wave = asyncio.Event()
    loop = asyncio.get_running_loop()
    entered = 0

    def admitted() -> None:
        nonlocal entered
        entered += 1
        if entered == callback_module._OWNER_WORKER_LIMIT:
            first_wave.set()

    def blocked(context: ToolContext, arguments: JsonObject) -> JsonObject:
        loop.call_soon_threadsafe(admitted)
        assert release.wait(5)
        return tool_success({})

    def healthy(context: ToolContext, arguments: JsonObject) -> JsonObject:
        return tool_success({})

    schema = {"type": "object"}
    registry.register("blocked", "Wait.", schema, blocked, extension="waiting")
    registry.register("other", "Read.", schema, healthy, extension="other")
    registry.register("builtin", "Read.", schema, offload_tool_handler(healthy))
    pending = [
        asyncio.create_task(registry.dispatch(make_context("blocked"), {}))
        for _ in range(worker_module.DEFAULT_TOOL_WORKER_LIMIT)
    ]
    try:
        await asyncio.wait_for(first_wave.wait(), timeout=2)
        for name in ("builtin", "other"):
            assert (await asyncio.wait_for(registry.dispatch(make_context(name), {}), 2))["ok"]
        assert entered == callback_module._OWNER_WORKER_LIMIT
        pending[-1].cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending[-1]
        pending[0].cancel()
        await asyncio.sleep(0)
        assert not pending[0].done()
    finally:
        release.set()
        outcomes = await asyncio.gather(*pending, return_exceptions=True)
    assert isinstance(outcomes[0], asyncio.CancelledError)
    assert entered == len(pending) - 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["denial", "removed", "replaced", "readiness"])
async def test_secret_preparation_cannot_outlive_the_tools_dispatch_authority(
    tmp_path: Path, changed: str
) -> None:
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    class Source(FakeSource):
        @override
        def resolve(self, reference: str, field_name: str) -> str:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return super().resolve(reference, field_name)

    store = SecretStore(
        data_directory(tmp_path),
        protections=(KeyFileProtection(directories=(tmp_path / "keys",)),),
    )
    secrets = AgentSecrets(store, clock=lambda: datetime.now(UTC))
    secrets.replace_sources([Source({"value": "prepared-credential"})])
    secret = secrets.create(
        name="api",
        kind="token",
        values={},
        actor="user",
        agents=["agent-1"],
        lifetime="once",
        session_id="session-1",
        source=SourceBinding("vault", "entry"),
        source_fields={"value": "value"},
    )
    called: list[str] = []
    registry = ToolRegistry()
    registry.set_secrets(secrets)
    ready = True

    def register(label: str) -> None:
        def handler(_context: ToolContext, _arguments: JsonObject) -> JsonObject:
            called.append(label)
            return tool_success({})

        registry.register(
            "fixture",
            "Fixture",
            {"type": "object"},
            handler,
            open_input_schema=True,
            secret_sinks={"content": "files"},
            ready=lambda: ready,
            readiness_retryable=True,
        )

    register("original")
    denied = False
    context = make_context(
        "fixture", tool_denial_resolver=lambda _name: "test-revoked" if denied else None
    )
    pending = asyncio.create_task(
        dispatch_as_executor(registry, context, {"content": "{{secret:API}}"})
    )
    try:
        await entered.wait()
        if changed == "denial":
            denied = True
        elif changed == "readiness":
            ready = False
        else:
            registry.unregister("fixture")
            if changed == "replaced":
                register("replacement")
    finally:
        release.set()
    result = await pending
    expected = {"removed": "tool_not_found", "readiness": "tool_not_ready"}
    assert result["error"]["code"] == expected.get(changed, "tool_not_allowed")
    if changed == "readiness":
        assert result["error"]["retryable"] is True
    assert called == []
    assert secrets.get(secret.id) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["unchanged", "denial", "removed", "replaced", "readiness"])
@pytest.mark.parametrize("offloaded", [False, True], ids=["extension", "builtin"])
async def test_tool_worker_admission_rechecks_authority_and_readiness(
    monkeypatch: pytest.MonkeyPatch, changed: str, offloaded: bool
) -> None:
    occupied = asyncio.Event()
    queued = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def occupy() -> None:
        loop.call_soon_threadsafe(occupied.set)
        assert release.wait(5)

    class Pool(BoundedWorkerPool):
        @override
        async def submit_guarded(self, guard, function, /, *arguments, **keywords):
            nonlocal blocker
            if function is not occupy and blocker is None:
                blocker = asyncio.create_task(self.run(occupy))
                await occupied.wait()
                queued.set()
            return await super().submit_guarded(guard, function, *arguments, **keywords)

    pool = Pool(name="test-tool-admission", max_workers=1)
    monkeypatch.setattr(callback_module._EXTENSION_WORKERS, "for_owner", lambda _: pool)
    monkeypatch.setattr(worker_module, "_TOOL_WORKERS", pool)
    registry = ToolRegistry()
    called: list[str] = []
    ready = True
    denied = False

    def register(label: str) -> None:
        def handler(_context: ToolContext, _arguments: JsonObject) -> JsonObject:
            called.append(label)
            return tool_success({})

        registry.register(
            "fixture",
            "Fixture",
            {"type": "object"},
            offload_tool_handler(handler) if offloaded else handler,
            extension=None if offloaded else "test",
            ready=lambda: ready,
            readiness_retryable=True,
        )

    register("original")
    blocker: asyncio.Task[None] | None = None
    context = make_context(
        "fixture", tool_denial_resolver=lambda _name: "test-revoked" if denied else None
    )
    pending = asyncio.create_task(dispatch_as_executor(registry, context, {}))
    try:
        await asyncio.wait_for(queued.wait(), 2)
        if changed == "denial":
            denied = True
        elif changed == "readiness":
            ready = False
        elif changed in {"removed", "replaced"}:
            registry.unregister("fixture")
            if changed == "replaced":
                register("replacement")
    finally:
        release.set()
        if blocker is not None:
            await blocker
    try:
        result = await pending
        if changed == "unchanged":
            assert result["ok"] and called == ["original"]
            return
        expected = {"removed": "tool_not_found", "readiness": "tool_not_ready"}
        assert result["error"]["code"] == expected.get(changed, "tool_not_allowed")
        if changed == "readiness":
            assert result["error"]["retryable"] is True
        assert called == []
    finally:
        pool.shutdown()


@pytest.mark.asyncio
async def test_offloaded_builtin_settles_when_cancelled_during_permission_revalidation() -> None:
    revalidating = asyncio.Event()
    release = asyncio.Event()
    handled = threading.Event()

    async def revalidate() -> None:
        revalidating.set()
        await release.wait()

    async def preflight(context: ToolContext, _arguments: JsonObject) -> None:
        context.add_permission_recheck(revalidate)

    def handler(_context: ToolContext, _arguments: JsonObject) -> JsonObject:
        handled.set()
        return tool_success({})

    registry = ToolRegistry()
    registry.register(
        "builtin",
        "Apply a change.",
        {"type": "object"},
        offload_tool_handler(handler),
        preflight=preflight,
    )
    pending = asyncio.create_task(registry.dispatch(make_context("builtin"), {}))
    try:
        await asyncio.wait_for(revalidating.wait(), 2)
    finally:
        pending.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert handled.is_set()
