"""Which Tool definitions the chat loop offers the Provider, and under which names."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from core.chat._prompt_block_epoch import PromptBlockPin
from core.chat._tool_epoch import ToolEpochPin, tool_change_from_note
from core.extensions.operations import ExtensionOperations
from core.model_tasks import TASK_IMAGE_UNDERSTANDING
from core.prompts.pinned_context import PINNED_DYNAMIC_BLOCKS_SLOT, PINNED_TOOL_DEFINITIONS_SLOT
from core.skills.policy import SkillPackageRef
from core.tools import (
    ANALYZE_IMAGE_TOOL_NAME,
    SHELL_TOOL_DESCRIPTION,
    SHELL_TOOL_NAME,
    SHELL_TOOL_PARAMETERS,
    FileReadState,
    ToolAccess,
    ToolContext,
    ToolRegistry,
    _tool_readiness,
    model_names,
    model_tool_name,
    register_apply_patch_tool,
    register_edit_tools,
    tool_success,
)
from core.tools.call_tool import register_call_tool
from core.tools.load_tools import register_load_tools_tool
from resources.extensions.mcp.extension import MCP_PARAMETERS, remote_tool_name
from tests.core.chat.chat_loop_support import (
    StubAdapter,
    StubAgent,
    StubModels,
    StubSkill,
    StubSkills,
    build_chat_loop,
    history,
)
from tests.core.chat.chat_loop_tools_test_support import (
    JsonObject,
    final,
    tool_results,
    tool_runtime,
    tool_turn,
)
from tests.core.tools.tools_test_support import changing_catalog


def _recording_handler(dispatched: list[str]) -> Any:
    def probe(context: ToolContext, _arguments: JsonObject) -> JsonObject:
        dispatched.append(context.tool_name)
        return tool_success({"id": context.tool_call_id})

    return probe


def _name_recording_tools(*names: str) -> tuple[ToolRegistry, list[str]]:
    dispatched: list[str] = []
    tools = ToolRegistry()
    for name in names:
        tools.register(name, "Probe Tool.", {"type": "object"}, _recording_handler(dispatched))
    return tools, dispatched


def _call_names(messages: list[Any]) -> list[str]:
    return [call.name for message in messages for call in message.tool_calls or []]


def _wire_call_names(request: JsonObject) -> list[str]:
    return [
        call["name"] for message in request["messages"] for call in message.get("tool_calls") or []
    ]


def _offered(request: JsonObject) -> set[str]:
    return {str(definition["name"]) for definition in request["kwargs"]["tools"]}


@pytest.mark.asyncio
async def test_provider_requests_use_model_tool_names_while_the_session_keeps_registry_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(model_names, "_MODEL_NAMES", {"probe": "host_probe"})
    monkeypatch.setattr(model_names, "_REGISTRY_NAMES", {"host_probe": "probe"})
    tools, dispatched = _name_recording_tools("probe")
    runtime = tool_runtime(
        tmp_path,
        tools,
        [tool_turn(("first", "host_probe")), final("done")],
        allowed_tools=["probe"],
    )

    await build_chat_loop(runtime).send("coder", "probe", session_id="session-one")

    assert dispatched == ["probe"]
    assert _call_names(history(runtime)) == ["probe"]
    follow_up = runtime.adapter.requests[1]
    assert [tool["name"] for tool in follow_up["kwargs"]["tools"]] == ["host_probe"]
    assert _wire_call_names(follow_up) == ["host_probe"]
    assert [m.get("name") for m in follow_up["messages"] if m["role"] == "tool"] == ["host_probe"]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,shell_name", [("linux", "bash"), ("windows", "powershell")])
async def test_ssh_shell_wire_name_and_history_follow_the_working_host(
    tmp_path: Path, platform: Any, shell_name: str
) -> None:
    from core.computers.ssh import SshDirectory
    from core.tools.background_tasks import (
        BACKGROUND_TASKS_TOOL_DESCRIPTION,
        BACKGROUND_TASKS_TOOL_PARAMETERS,
    )

    tools = ToolRegistry()
    dispatched: list[str] = []
    tools.register(
        "bash",
        SHELL_TOOL_DESCRIPTION,
        SHELL_TOOL_PARAMETERS,
        _recording_handler(dispatched),
        open_input_schema=True,
    )
    tools.register(
        "background_tasks",
        BACKGROUND_TASKS_TOOL_DESCRIPTION,
        BACKGROUND_TASKS_TOOL_PARAMETERS,
        _recording_handler(dispatched),
        open_input_schema=True,
    )
    tools.register(
        "code_mode",
        "Execute Python on the server.",
        {"type": "object"},
        _recording_handler(dispatched),
        constraints=("local_working_directory",),
    )
    runtime = tool_runtime(
        tmp_path,
        tools,
        [tool_turn(("one", shell_name, {"command": "echo ready"})), final("done")],
        allowed_tools=["bash", "background_tasks", "code_mode"],
    )
    target = SshDirectory("test-host", "/srv/repo" if platform == "linux" else "/C:/repo", platform)
    runtime.chat_sessions.create(
        "coder", session_id="session-one", working_project_id=None, ssh_directory=target
    )
    await build_chat_loop(runtime).send("coder", "read the project", session_id="session-one")
    assert dispatched == ["bash"]
    assert _call_names(history(runtime)) == ["bash"]
    wire = runtime.adapter.requests[-1]
    assert _wire_call_names(wire) == [shell_name]
    definitions = {definition["name"]: definition for definition in wire["kwargs"]["tools"]}
    paging = definitions["background_tasks"]["parameters"]["properties"]
    assert {"offset", "limit"} <= paging.keys()
    assert "Remote processes can keep running" in paging["action"]["description"]
    assert "code_mode" not in definitions
    definition = definitions[shell_name]
    assert "SSH" in definition["description"]
    assert "env_keys" not in definition["parameters"]["properties"]
    assert "detached" not in definition["parameters"]["properties"]


@pytest.mark.asyncio
async def test_ssh_keeps_local_only_tools_hidden_until_reenabled(tmp_path: Path) -> None:
    from core.computers.ssh import SshDirectory

    allowed = ["probe", "revoked", "ordinary"]
    tools, dispatched = _name_recording_tools(*allowed)
    runtime = tool_runtime(tmp_path, tools, [final("done")] * 7, allowed_tools=allowed)
    runtime.chat_sessions.create(
        "coder",
        session_id="session-one",
        working_project_id=None,
        ssh_directory=SshDirectory("test-host", "/srv/repo", "linux"),
    )
    loop = build_chat_loop(runtime)

    async def expect_tools(*names: str) -> None:
        await loop.send("coder", "continue", session_id="session-one")
        # A normal removal leaves the definition in the pinned list.
        assert _offered(runtime.adapter.requests[-1]) == {"ordinary", *names}

    await expect_tools("probe", "revoked")
    allowed.remove("revoked")
    tools.unregister("ordinary")
    await expect_tools("probe", "revoked")
    for name in ("probe", "revoked"):
        tools.unregister(name)
        tools.register(
            name,
            "Local.",
            {"type": "object"},
            _recording_handler(dispatched),
            constraints=("local_working_directory",),
        )
    await expect_tools()
    await expect_tools()
    for name in ("probe", "revoked"):
        tools.unregister(name)
    await expect_tools()
    assert _reminders(runtime.adapter.requests[-1]).count("<system-reminder>") == 3
    for name in ("probe", "revoked"):
        tools.register(name, "Back.", {"type": "object"}, _recording_handler(dispatched))
    await expect_tools("probe")
    allowed.append("revoked")
    tools.unregister("probe")
    await expect_tools("probe", "revoked")

    assert _tools_sent(runtime)[-1] == _tools_sent(runtime)[0]
    hidden = [name for kind, name in _announced(runtime) if kind == "ssh_hidden"]
    assert sorted(hidden) == ["probe", "revoked"]


@pytest.mark.asyncio
async def test_damaged_unicode_is_refused_before_running_or_forwarding_code(
    tmp_path: Path,
) -> None:
    tools = ToolRegistry()
    executed: list[str] = []

    def shell(_context: ToolContext, arguments: JsonObject) -> JsonObject:
        executed.append(arguments["command"])
        return tool_success({})

    tools.register(
        "bash",
        "Run.",
        {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "additionalProperties": False,
        },
        shell,
    )
    for name in ("code_mode", "call_tool"):
        tools.register(name, "Run.", {"type": "object"}, _recording_handler(executed))
    runtime = tool_runtime(
        tmp_path,
        tools,
        [
            tool_turn(
                ("bad", "functions.bash", {"command": "echo \ud800"}),
                ("bad-code", "code_mode", {"code": "print('\udfff')"}),
                (
                    "forwarded",
                    "call_tool",
                    {
                        "name": "bash",
                        "arguments": {"command": "echo \ud800", "\ud800": 1, "\uff01": 2},
                    },
                ),
                ("valid", "bash", {"command": "echo \ufffd 🎉"}),
            ),
            final("done"),
        ],
    )
    await build_chat_loop(runtime).send("coder", "Run the commands", session_id="session-one")
    assert executed == ["echo \ufffd 🎉"]
    messages = history(runtime)
    assert [
        call.id
        for message in messages
        for call in message.tool_calls or []
        if call.rejection and call.rejection.code == "invalid_arguments"
    ] == ["bad", "bad-code", "forwarded"]
    # Replacing a key with U+FFFD changes its sort position. The follow-up
    # request must already use the same order as the stored Tool Calls.
    live = next(
        m["tool_calls"] for m in runtime.adapter.requests[-1]["messages"] if m.get("tool_calls")
    )
    stored = next(m.tool_calls for m in messages if m.tool_calls)
    assert json.dumps([call["arguments"] for call in live]) == json.dumps(
        [call.arguments for call in stored]
    )
    *refused, accepted = tool_results(messages)
    assert [result["error"]["code"] for result in refused] == ["invalid_arguments"] * 3
    assert accepted["ok"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_loading",
    [None, {"on_demand": True, "always_loaded": []}],
    ids=["listed", "on-demand"],
)
async def test_tool_called_by_another_harness_name_runs_and_is_stored_under_its_name(
    tmp_path: Path, tool_loading: dict[str, Any] | None
) -> None:
    # "fetch" is registered but not offered: it keeps its own name and is refused rather
    # than remapped to the offered web_fetch. An On-demand Tool resolves before it is loaded.
    tools, dispatched = _name_recording_tools("web_fetch", "fetch", "background_tasks", "computer")
    register_load_tools_tool(tools)
    runtime = tool_runtime(
        tmp_path,
        tools,
        [
            tool_turn(
                ("first", "functions.WebFetch"),
                ("second", "TodoWrite", {"todos": [{"content": "Fetch"}]}),
                ("third", "fetch"),
                ("fourth", "KillShell"),
                ("fifth", "computer_action"),
                ("sixth", "functions.fetch"),
            ),
            final("done"),
        ],
        allowed_tools=["web_fetch", "background_tasks", "computer"],
        tool_loading=tool_loading,
    )

    await build_chat_loop(runtime).send("coder", "fetch", session_id="session-one")

    messages = history(runtime)
    assert ("background_tasks" in _offered(runtime.adapter.requests[0])) is (tool_loading is None)
    # Parallel handlers may start out of order; persisted Calls and Results may not.
    assert sorted(dispatched) == ["background_tasks", "computer", "web_fetch"]
    assert _call_names(messages) == [
        "web_fetch",
        "TodoWrite",
        "fetch",
        "background_tasks",
        "computer",
        "fetch",
    ]
    assert [(m.tool_call_id, m.name) for m in messages if m.role == "tool"] == [
        ("first", "web_fetch"),
        ("second", "TodoWrite"),
        ("third", "fetch"),
        ("fourth", "background_tasks"),
        ("fifth", "computer"),
        ("sixth", "fetch"),
    ]
    results = tool_results(messages)
    assert [result["data"]["id"] for result in results if result["ok"]] == [
        "first",
        "fourth",
        "fifth",
    ]
    unknown = next(m for m in messages if m.role == "tool" and m.name == "TodoWrite")
    assert "Unknown Tool: TodoWrite. Call one of the available Tools instead: " in str(
        unknown.content
    )
    assert results[2]["error"]["code"] == "tool_not_allowed"
    assert results[5]["error"]["code"] == "tool_not_allowed"
    assert _wire_call_names(runtime.adapter.requests[1]) == [
        "web_fetch",
        "TodoWrite",
        "fetch",
        "background_tasks",
        "computer",
        "fetch",
    ]


@pytest.mark.asyncio
async def test_ambiguous_tool_spelling_never_dispatches_a_harness_alias(tmp_path: Path) -> None:
    tools, dispatched = _name_recording_tools("read", "read_file", "readfile")
    runtime = tool_runtime(tmp_path, tools, [tool_turn(("ambiguous", "ReadFile")), final("done")])

    await build_chat_loop(runtime).send("coder", "read", session_id="session-one")

    messages = history(runtime)
    assert dispatched == []
    assert _call_names(messages) == ["ReadFile"]
    assert tool_results(messages)[0]["error"]["code"] == "tool_not_found"


@pytest.mark.asyncio
async def test_shell_definition_carries_the_host_shell_name(tmp_path: Path) -> None:
    tools = ToolRegistry()
    tools.register(
        SHELL_TOOL_NAME,
        SHELL_TOOL_DESCRIPTION,
        SHELL_TOOL_PARAMETERS,
        lambda _context, _arguments: tool_success({"status": "exited"}),
        open_input_schema=True,
    )
    runtime = tool_runtime(tmp_path, tools, [final("done")], allowed_tools=[SHELL_TOOL_NAME])

    await build_chat_loop(runtime).send("coder", "Run it", session_id="session-one")

    shell = runtime.adapter.requests[0]["kwargs"]["tools"][0]
    # The Provider request carries the name the Model knows on this host.
    assert shell["name"] == model_tool_name(SHELL_TOOL_NAME)
    assert shell["description"] == SHELL_TOOL_DESCRIPTION
    assert shell["parameters"]["properties"]["run_in_background"]["type"] == "boolean"


def _tools_sent(runtime: Any) -> list[list[JsonObject]]:
    return [request["kwargs"]["tools"] for request in runtime.adapter.requests]


def _announced(runtime: Any, session_id: str = "session-one") -> list[tuple[str, str]]:
    changes = [tool_change_from_note(message) for message in history(runtime, session_id)]
    return [(change.change, change.tool) for change in changes if change is not None]


def _reminders(request: JsonObject) -> str:
    return "\n".join(
        str(message["content"])
        for message in request["messages"]
        if message["role"] == "user" and "<system-reminder>" in str(message["content"])
    )


_PATH_PARAMETERS = {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"],
    "additionalProperties": False,
}
# Keys in the author's order, which is not alphabetical at any level.
_ORDERED_PARAMETERS = {
    "type": "object",
    "properties": {
        "zeta": {"type": "string", "description": "Listed first."},
        "alpha": {"type": "integer"},
    },
    "required": ["zeta"],
    "additionalProperties": False,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("old_pin", [False, True], ids=["fresh", "previously-granted"])
async def test_bundled_docs_never_expose_the_app_agents_private_cli_tool(
    tmp_path: Path, old_pin: bool
) -> None:
    registry = ToolRegistry()
    dispatched: list[str] = []
    registry.register(
        "vbot",
        "Run the CLI.",
        {"type": "object"},
        _recording_handler(dispatched),
        session_scoped=True,
        catalog_visible=False,
    )
    runtime = tool_runtime(
        tmp_path,
        registry,
        [tool_turn(("guessed", "vbot")), final("done")],
        allowed_tools=["vbot"],
    )
    runtime.skills = StubSkills(
        [
            StubSkill(
                "vbot-docs",
                "Docs",
                tmp_path / "SKILL.md",
                package_ref=SkillPackageRef("bundled", "vbot-docs"),
            )
        ]
    )
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    if old_pin:
        definitions = registry.provider_definitions(session_grants=("vbot",))
        pin = ToolEpochPin(epoch="old", definitions=tuple(definitions))
        runtime.chat_sessions.ensure_prompt_pin(
            session.address, PINNED_TOOL_DEFINITIONS_SLOT, pin.to_payload(), lambda _: False
        )
    await build_chat_loop(runtime).send("coder", "Check the server", session_id=session.id)

    assert all("vbot" not in _offered(request) for request in runtime.adapter.requests)
    assert dispatched == []
    assert not tool_results(history(runtime))[0]["ok"]


@pytest.mark.asyncio
async def test_a_tool_enabled_mid_run_is_announced_while_the_tool_list_stays_pinned(
    tmp_path: Path,
) -> None:
    tools = ToolRegistry()
    operations = ExtensionOperations("test")
    operations.bind(tools)
    calls: list[JsonObject] = []

    async def installed(_context: ToolContext, arguments: JsonObject) -> JsonObject:
        calls.append(arguments)
        return tool_success({"sentinel": True})

    async def install(_context: ToolContext, _arguments: JsonObject) -> JsonObject:
        operations.replace_tools(
            "connection",
            [
                {
                    "name": "installed",
                    "description": "Installed Tool.",
                    "parameters": _PATH_PARAMETERS,
                    "handler": installed,
                }
            ],
        )
        return tool_success({"installed": True})

    tools.register("install", "Install a Tool.", _ORDERED_PARAMETERS, install)
    runtime = tool_runtime(
        tmp_path,
        tools,
        [
            tool_turn(("install", "install", {"zeta": "now"})),
            # Another harness's spelling resolves to the announced Tool.
            tool_turn(("use", "functions.installed", {"path": "a"})),
            final("finished"),
            final("again"),
            final("after restart"),
        ],
    )

    await build_chat_loop(runtime).send("coder", "install and use", session_id="session-one")
    await build_chat_loop(runtime).send("coder", "once more", session_id="session-one")
    # A restarted runtime on the same storage reads the pinned bytes back.
    runtime.chat_sessions.close()
    runtime = tool_runtime(tmp_path, tools, [], adapter=runtime.adapter)
    await build_chat_loop(runtime).send("coder", "and again", session_id="session-one")

    first, after_install = runtime.adapter.requests[:2]
    assert calls == [{"path": "a"}]
    assert "installed" not in _offered(first)
    # Byte-identical from the pinning request on, across Runs and the restart,
    # with every definition's keys in the order its author wrote them.
    pinned_bytes = json.dumps(first["kwargs"]["tools"])
    assert [json.dumps(sent) for sent in _tools_sent(runtime)] == [pinned_bytes] * 5
    install_definition = next(t for t in first["kwargs"]["tools"] if t["name"] == "install")
    assert json.dumps(install_definition["parameters"]) == json.dumps(_ORDERED_PARAMETERS)
    # The announcement follows the Tool Result that caused it, and only once.
    assert [message["role"] for message in after_install["messages"]] == [
        "system",
        "user",
        "assistant",
        "tool",
        "user",
    ]
    assert "The Tool installed was enabled for you in this Session." in _reminders(after_install)
    assert _announced(runtime) == [("added", "installed")]


@pytest.mark.asyncio
async def test_an_announced_tool_removed_again_fails_as_removed_under_its_own_name(
    tmp_path: Path,
) -> None:
    tools, dispatched = _name_recording_tools("web_fetch")
    runtime = tool_runtime(
        tmp_path,
        tools,
        [
            final("ready"),
            final("added"),
            tool_turn(("gone", "fetch")),
            final("done"),
            final("back"),
        ],
    )
    loop = build_chat_loop(runtime)
    handler = tools.get("web_fetch").handler
    # An open schema compiles only under its registered Tool's permission, which
    # the Session keeps no trace of once the Tool is unregistered.
    open_parameters = {"type": "object", "properties": {"url": {"type": "string"}}}

    def register_fetch() -> None:
        tools.register("fetch", "Probe Tool.", open_parameters, handler, open_input_schema=True)

    await loop.send("coder", "Start", session_id="session-one")
    register_fetch()
    await loop.send("coder", "Added", session_id="session-one")
    tools.unregister("fetch")
    await loop.send("coder", "Fetch it", session_id="session-one")
    register_fetch()
    await loop.send("coder", "Back", session_id="session-one")

    # "fetch" is no longer registered, yet it never maps to the listed web_fetch.
    assert dispatched == []
    assert _call_names(history(runtime)) == ["fetch"]
    assert tool_results(history(runtime))[0]["error"]["code"] == "tool_removed"
    assert _announced(runtime) == [("added", "fetch"), ("removed", "fetch"), ("added", "fetch")]
    assert "The Tool fetch was removed from your Tools in this Session." in _reminders(
        runtime.adapter.requests[2]
    )
    assert _tools_sent(runtime) == [_tools_sent(runtime)[0]] * 5


@pytest.mark.asyncio
async def test_chat_omits_a_tool_that_stopped_being_ready_during_an_earlier_check(
    tmp_path: Path,
) -> None:
    async with changing_catalog(initial=True) as tools:
        runtime = tool_runtime(tmp_path, tools, [final("done")], allowed_tools=["a_gate", "z_gate"])
        offered = await build_chat_loop(runtime).preview_tool_definitions(
            runtime.agents.get("coder")
        )
        assert [tool["name"] for tool in offered] == ["z_gate"]


@pytest.mark.asyncio
async def test_readiness_never_removes_a_listed_tool_and_a_tool_ready_later_is_announced(
    tmp_path: Path,
) -> None:
    ready = {"probe": True, "late": False}
    tools, dispatched = _name_recording_tools()
    for name in ready:

        def is_ready(name: str = name) -> bool:
            return ready[name]

        tools.register(
            name,
            "Probe Tool.",
            {"type": "object"},
            _recording_handler(dispatched),
            ready=is_ready,
        )
    runtime = tool_runtime(
        tmp_path,
        tools,
        [final("ready"), tool_turn(("first", "probe"), ("second", "late")), final("done")],
    )
    loop = build_chat_loop(runtime)

    await loop.send("coder", "Start", session_id="session-one")
    ready.update(probe=False, late=True)
    await loop.send("coder", "Use both", session_id="session-one")

    assert dispatched == ["late"]
    assert [result["ok"] for result in tool_results(history(runtime))] == [False, True]
    assert tool_results(history(runtime))[0]["error"]["code"] == "tool_not_ready"
    assert _announced(runtime) == [("added", "late")]
    assert "late" not in _offered(runtime.adapter.requests[0])
    assert _tools_sent(runtime) == [_tools_sent(runtime)[0]] * 3


@pytest.mark.asyncio
async def test_blocked_extension_normalizer_leaves_other_chats_running(tmp_path: Path) -> None:
    tools, effects = _name_recording_tools()
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()

    def repair(arguments):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return arguments

    async def preflight(_context, _arguments):
        effects.append("preflight")

    tools.register(
        "slow",
        "Wait.",
        {"type": "object"},
        _recording_handler(effects),
        extension="slow_owner",
        argument_normalizer=repair,
        preflight=preflight,
    )
    runtime = tool_runtime(
        tmp_path, tools, [tool_turn(("call", "slow")), final("independent"), final("finished")]
    )
    chat = build_chat_loop(runtime)
    busy = asyncio.create_task(chat.send("coder", "Use slow", session_id="busy"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(chat.send("coder", "Hello", session_id="independent"), 2)
        assert any(message.content == "independent" for message in history(runtime, "independent"))
        tools.unregister("slow")
        tools.register(
            "slow",
            "Replacement.",
            {"type": "object"},
            _recording_handler(effects),
            extension="slow_owner",
        )
    finally:
        release.set()
        await busy
    assert effects == []
    assert tool_results(history(runtime, "busy"))[0]["error"]["code"] == "tool_not_allowed"


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["slow", None], ids=["extension", "builtin"])
async def test_stalled_readiness_leaves_other_chats_tools_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str | None
) -> None:
    tools, dispatched = _name_recording_tools("healthy")
    entered, returned = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    serving = asyncio.get_running_loop()
    calls = 0

    def ready() -> bool:
        nonlocal calls
        calls += 1
        assert threading.get_ident() != serving_thread
        serving.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        serving.call_soon_threadsafe(returned.set)
        return True

    serving_thread = threading.get_ident()
    tools.register(
        "slow",
        "May wait.",
        {"type": "object"},
        _recording_handler(dispatched),
        extension=owner,
        ready=ready,
    )
    runtime = tool_runtime(tmp_path, tools, [final("done")])
    chat = build_chat_loop(runtime)
    agent = runtime.agents.get("coder")
    monkeypatch.setattr(_tool_readiness, "_READINESS_TIMEOUT", 0.15)
    queries = [asyncio.create_task(chat.preview_tool_definitions(agent)) for _ in range(4)]
    try:
        await asyncio.wait_for(entered.wait(), 2)
        for offered in await asyncio.wait_for(asyncio.gather(*queries), 2):
            assert {item["name"] for item in offered}.intersection({"healthy", "slow"}) == {
                "healthy"
            }
        assert calls == 1
        # An already stalled predicate returns unavailable immediately while
        # its original worker stays occupied, even with a longer new deadline.
        monkeypatch.setattr(_tool_readiness, "_READINESS_TIMEOUT", 5)
        offered = await asyncio.wait_for(chat.preview_tool_definitions(agent), 1)
        assert "slow" not in {item["name"] for item in offered}
        await asyncio.wait_for(chat.send("coder", "Hello", session_id="other-chat"), 2)
        assert "healthy" in _offered(runtime.adapter.requests[-1])
        assert "slow" not in _offered(runtime.adapter.requests[-1])
        assert calls == 1
    finally:
        release.set()
        await asyncio.gather(*queries, return_exceptions=True)
    await asyncio.wait_for(returned.wait(), 1)
    async with asyncio.timeout(2):
        while "slow" not in {item["name"] for item in await chat.preview_tool_definitions(agent)}:
            await asyncio.sleep(0)
    assert calls >= 2


@pytest.mark.asyncio
async def test_an_announced_tool_change_reaches_the_session_and_validates_calls(
    tmp_path: Path,
) -> None:
    tools, dispatched = _name_recording_tools()

    def register_probe(parameters: JsonObject, **options: Any) -> None:
        tools.register(
            "probe",
            "Probe Tool.",
            parameters,
            _recording_handler(dispatched),
            **options,
        )

    register_probe(_PATH_PARAMETERS)
    runtime = tool_runtime(
        tmp_path,
        tools,
        [
            final("ready"),
            tool_turn(("old", "probe", {"path": "a"}), ("new", "probe", {"count": 1})),
            final("done"),
        ],
    )
    loop = build_chat_loop(runtime)

    await loop.send("coder", "Start", session_id="session-one")
    tools.unregister("probe")
    register_probe(
        {
            "type": "object",
            "properties": {"count": {"type": "integer"}},
            "required": ["count"],
            "additionalProperties": False,
        },
        # The Tool declares which of its changes reach a Session that knows it.
        announce_changes=["parameters"],
    )
    await loop.send("coder", "Use it", session_id="session-one")

    assert dispatched == ["probe"]
    assert [result["ok"] for result in tool_results(history(runtime))] == [False, True]
    assert _announced(runtime) == [("changed", "probe")]
    reminders = _reminders(runtime.adapter.requests[1])
    assert "The Tool probe changed in this Session." in reminders
    assert "\nDescription: Probe Tool.\n" in reminders
    assert _tools_sent(runtime) == [_tools_sent(runtime)[0]] * 3


def _analyze_image_runtime(
    tmp_path: Path,
    *,
    model: str,
    image_input: bool,
    wire_images: bool,
    task_available: bool,
    responses: int = 1,
) -> Any:
    tools = ToolRegistry()
    tools.register(
        ANALYZE_IMAGE_TOOL_NAME,
        "Analyze images.",
        {"type": "object"},
        lambda _context, _arguments: tool_success({"analysis": "ok"}),
    )
    provider, model_id = model.split("/")
    return tool_runtime(
        tmp_path,
        tools,
        [],
        model=model,
        allowed_tools=[ANALYZE_IMAGE_TOOL_NAME],
        adapter=StubAdapter(
            [final("done")] * responses,
            wire_media_types=frozenset({"image/png"}) if wire_images else frozenset(),
        ),
        models=StubModels(
            {(provider, model_id): 128_000},
            input_modalities={
                (provider, model_id): ("text", "image") if image_input else ("text",)
            },
        ),
        available_task_models={TASK_IMAGE_UNDERSTANDING} if task_available else set(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("image_input", "wire_images", "task_available", "visible"),
    [
        (False, False, True, True),
        (True, True, True, False),
        (True, False, True, True),
        (False, False, False, False),
    ],
    ids=[
        "text-route-with-binding",
        "route-views-images",
        "model-views-images-but-wire-does-not",
        "no-usable-binding",
    ],
)
async def test_analyze_image_is_offered_only_when_the_route_cannot_view_images_itself(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    image_input: bool,
    wire_images: bool,
    task_available: bool,
    visible: bool,
) -> None:
    runtime = _analyze_image_runtime(
        tmp_path,
        model="openai/route-model",
        image_input=image_input,
        wire_images=wire_images,
        task_available=task_available,
    )
    get_adapter = runtime.get_adapter
    loop_thread = threading.get_ident()

    def prepare_adapter(connection: Any) -> Any:
        assert threading.get_ident() != loop_thread
        return get_adapter(connection)

    monkeypatch.setattr(runtime, "get_adapter", prepare_adapter)
    loop = build_chat_loop(runtime)

    preview = await loop.preview_tool_definitions(runtime.agents.get("coder"))
    assert not runtime.adapter.requests
    await loop.send("coder", "Inspect the image", session_id="s1")

    assert (ANALYZE_IMAGE_TOOL_NAME in {tool["name"] for tool in preview}) is visible
    assert (ANALYZE_IMAGE_TOOL_NAME in _offered(runtime.adapter.requests[0])) is visible
    effective_names = runtime.system_prompts.effective_tool_name_calls[-1]
    assert (ANALYZE_IMAGE_TOOL_NAME in effective_names) is visible


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_withdrawn", [True, False], ids=["backend-gone", "route-views"])
async def test_a_listed_analyze_image_is_removed_only_when_its_backend_is_withdrawn(
    tmp_path: Path, backend_withdrawn: bool
) -> None:
    runtime = _analyze_image_runtime(
        tmp_path,
        model="openai/route-model",
        image_input=False,
        wire_images=False,
        task_available=True,
    )
    first_adapter = runtime.adapter
    await build_chat_loop(runtime).send("coder", "First", session_id="s1")
    if backend_withdrawn:
        runtime.available_task_models.clear()
    else:
        # The Session moves to a route that views images itself.
        runtime.models = StubModels(
            {("openai", "route-model"): 128_000},
            input_modalities={("openai", "route-model"): ("text", "image")},
        )
    runtime.adapter = StubAdapter([final("done")], wire_media_types=frozenset({"image/png"}))
    await build_chat_loop(runtime).send("coder", "Second", session_id="s1")

    first_tools = first_adapter.requests[0]["kwargs"]["tools"]
    assert ANALYZE_IMAGE_TOOL_NAME in {tool["name"] for tool in first_tools}
    assert runtime.adapter.requests[0]["kwargs"]["tools"] == first_tools
    assert _announced(runtime, "s1") == (
        [("removed", ANALYZE_IMAGE_TOOL_NAME)] if backend_withdrawn else []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy", "available", "visible"),
    [
        (ToolAccess(mode="all"), True, False),
        (ToolAccess(mode="all", granted=(ANALYZE_IMAGE_TOOL_NAME,)), True, True),
        (ToolAccess(mode="all", granted=(ANALYZE_IMAGE_TOOL_NAME,)), False, False),
        (ToolAccess(mode="none", granted=(ANALYZE_IMAGE_TOOL_NAME,)), True, False),
        (
            ToolAccess(
                mode="selected",
                denied=(ANALYZE_IMAGE_TOOL_NAME,),
                granted=(ANALYZE_IMAGE_TOOL_NAME,),
            ),
            True,
            False,
        ),
    ],
    ids=["no-grant", "granted", "granted-unavailable", "no-tools", "denied-wins"],
)
async def test_analyze_image_vision_grant_is_stable_and_respects_availability(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: ToolAccess,
    available: bool,
    visible: bool,
) -> None:
    monkeypatch.setattr(StubAgent, "tool_access", property(lambda _self: policy))
    runtime = _analyze_image_runtime(
        tmp_path,
        model="openai/vision-model",
        image_input=True,
        wire_images=True,
        task_available=available,
        responses=2,
    )
    loop = build_chat_loop(runtime)
    preview = await loop.preview_tool_definitions(runtime.agents.get("coder"))
    assert not runtime.adapter.requests
    assert (ANALYZE_IMAGE_TOOL_NAME in {tool["name"] for tool in preview}) is visible

    for message in ("Read the handwriting with analyze_image", "What is two plus two?"):
        await loop.send("coder", message, session_id="s1")
        assert (
            ANALYZE_IMAGE_TOOL_NAME in runtime.system_prompts.effective_tool_name_calls[-1]
        ) is visible

    assert [request["kwargs"]["tools"] for request in runtime.adapter.requests] == [preview] * 2


@pytest.mark.asyncio
async def test_tool_restriction_denies_dispatch_without_changing_offered_definitions(
    tmp_path: Path,
) -> None:
    # A restricted Run dispatches only the listed Tools and fails every other call as
    # tool_not_allowed. The wire definitions, the System Prompt and the Tool names the
    # prompt is built from stay identical to an unrestricted Run, so the prompt cache holds.
    requests: dict[str, JsonObject] = {}
    dispatched: dict[str, list[str]] = {}
    results: dict[str, list[JsonObject]] = {}
    prompt_tool_names: dict[str, list[tuple[str, ...]]] = {}
    for label, restriction in (("restricted", ("memory",)), ("unrestricted", None)):
        tools, dispatched[label] = _name_recording_tools("memory", "weather")
        data_dir = tmp_path / label
        data_dir.mkdir()
        runtime = tool_runtime(
            data_dir,
            tools,
            [tool_turn(("call_memory", "memory"), ("call_weather", "weather")), final("done")],
        )
        runtime.chat_sessions.create("coder", session_id="session-one")
        run = await build_chat_loop(runtime).start_run(
            "coder", "Go", session_id="session-one", tool_restriction=restriction
        )
        await run.wait()
        requests[label] = runtime.adapter.requests[0]
        results[label] = tool_results(history(runtime))
        prompt_tool_names[label] = runtime.system_prompts.effective_tool_name_calls

    assert dispatched == {"restricted": ["memory"], "unrestricted": ["memory", "weather"]}
    memory_result, weather_result = results["restricted"]
    assert (memory_result["ok"], weather_result["ok"]) == (True, False)
    assert weather_result["error"]["code"] == "tool_not_allowed"
    restricted, unrestricted = requests["restricted"], requests["unrestricted"]
    assert json.dumps(restricted["kwargs"]["tools"]) == json.dumps(unrestricted["kwargs"]["tools"])
    assert restricted["messages"][0]["content"] == unrestricted["messages"][0]["content"]
    assert prompt_tool_names["restricted"] == prompt_tool_names["unrestricted"]
    assert [set(names) for names in prompt_tool_names["restricted"]] == [_offered(unrestricted)]


EDIT_TOOLS = {"apply_patch", "edit", "write"}


def _file_edit_runtime(tmp_path: Path, family: str, responses: list[JsonObject]) -> Any:
    state = FileReadState()
    tools = ToolRegistry()
    register_apply_patch_tool(tools, file_state=state)
    register_edit_tools(tools, file_state=state)
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return tool_runtime(
        tmp_path,
        tools,
        responses,
        model="provider/route-model",
        workspace=workspace,
        models=StubModels(
            {("provider", "route-model"): 128_000}, families={("provider", "route-model"): family}
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("family", "offered"),
    [
        ("gpt", {"apply_patch"}),
        ("o-mini", {"apply_patch"}),
        ("claude-sonnet", {"edit", "write"}),
        ("gpt-oss", {"edit", "write"}),
        ("", {"edit", "write"}),
    ],
)
async def test_the_model_family_decides_which_file_edit_tools_are_offered(
    tmp_path: Path, family: str, offered: set[str]
) -> None:
    runtime = _file_edit_runtime(tmp_path, family, [final("done")])
    loop = build_chat_loop(runtime)

    preview = await loop.preview_tool_definitions(runtime.agents.get("coder"))
    await loop.send("coder", "Change a file", session_id="s1")

    assert {tool["name"] for tool in preview} & EDIT_TOOLS == offered
    assert _offered(runtime.adapter.requests[0]) & EDIT_TOOLS == offered


@pytest.mark.asyncio
async def test_a_model_change_keeps_the_file_edit_tools_of_the_prompt_epoch(
    tmp_path: Path,
) -> None:
    runtime = _file_edit_runtime(tmp_path, "claude-sonnet", [final("first")])
    await build_chat_loop(runtime).send("coder", "First", session_id="s1")
    pinned = runtime.adapter.requests[0]["kwargs"]["tools"]

    # The Session moves to a GPT Model; the epoch keeps edit and write.
    runtime.models = StubModels(
        {("provider", "route-model"): 128_000}, families={("provider", "route-model"): "gpt"}
    )
    runtime.adapter = StubAdapter(
        [
            tool_turn(
                (
                    "call_patch",
                    "apply_patch",
                    {"patch": "*** Begin Patch\n*** Add File: a.txt\n+a\n*** End Patch"},
                ),
                ("call_write", "write", {"path": "b.txt", "content": "b\n"}),
            ),
            final("second"),
        ]
    )
    await build_chat_loop(runtime).send("coder", "Second", session_id="s1")

    assert {tool["name"] for tool in pinned} & EDIT_TOOLS == {"edit", "write"}
    assert [request["kwargs"]["tools"] for request in runtime.adapter.requests] == [pinned] * 2
    assert _announced(runtime, "s1") == []
    # A call to apply_patch, which this epoch never offered, runs as apply_patch.
    messages = history(runtime, "s1")
    assert _call_names(messages) == ["apply_patch", "write"]
    assert [result["ok"] for result in tool_results(messages)] == [True, True]
    assert (tmp_path / "workspace" / "a.txt").read_bytes() == b"a\n"


_SEARCH_PARAMETERS = {
    "type": "object",
    "properties": {"query": {"type": "string"}},
    "required": ["query"],
    "additionalProperties": False,
}
_SEARCH = {
    "name": "search",
    "description": "Search the web. Returns ranked hits.",
    "parameters": _SEARCH_PARAMETERS,
}
_FETCH = {"name": "fetch", "description": "Fetch a page.", "parameters": {"type": "object"}}
_ON_DEMAND = {"on_demand": True, "always_loaded": ["read"]}


def _on_demand_tools(*, call_tool: bool = True) -> tuple[ToolRegistry, list[str]]:
    """``read`` stays in the Tool list; ``search`` and ``fetch`` load on demand.

    Without *call_tool* the registry lacks it, as for an epoch older than the proxy.
    """
    dispatched: list[str] = []
    tools = ToolRegistry()
    register_load_tools_tool(tools)
    if call_tool:
        register_call_tool(tools)
    tools.register("read", "Read a file.", {"type": "object"}, _recording_handler(dispatched))
    tools.register(
        "search", str(_SEARCH["description"]), _SEARCH_PARAMETERS, _recording_handler(dispatched)
    )
    tools.register(
        "fetch",
        str(_FETCH["description"]),
        {"type": "object"},
        _recording_handler(dispatched),
        summary="Fetch one web page.",
    )
    return tools, dispatched


def _loaded_text(result: JsonObject) -> str:
    assert result["ok"], result
    return str(result["data"]["content"])


@pytest.mark.asyncio
async def test_on_demand_tools_are_listed_in_the_system_prompt_and_loaded_when_needed(
    tmp_path: Path,
) -> None:
    tools, dispatched = _on_demand_tools()
    runtime = tool_runtime(
        tmp_path,
        tools,
        [],
        allowed_tools=["read", "search", "fetch"],
        tool_loading=_ON_DEMAND,
        adapter=StubAdapter(
            [
                tool_turn(("load", "load_tools", {"names": ["search"]})),
                # Loading grants nothing: fetch runs without being loaded first.
                tool_turn(
                    ("use", "call_tool", {"name": "search", "arguments": {"query": "vbot"}}),
                    ("direct", "call_tool", {"name": "fetch"}),
                ),
                final("done"),
                tool_turn(("again", "load_tools", {"names": "search, fetch"})),
                final("bye"),
            ],
        ),
    )
    loop = build_chat_loop(runtime)

    await loop.send("coder", "Search", session_id="session-one")
    await loop.send("coder", "Again", session_id="session-one")

    requests = runtime.adapter.requests
    assert dispatched == ["search", "fetch"]
    pinned = _tools_sent(runtime)[0]
    assert [tool["name"] for tool in pinned] == ["read", "call_tool", "load_tools"]
    assert _tools_sent(runtime) == [pinned] * 5
    # The System Prompt lists the On-demand Tools by summary and stays the same throughout.
    system = requests[0]["messages"][0]["content"]
    assert "- fetch: Fetch one web page.\n- search: Search the web." in system
    assert [request["messages"][0]["content"] for request in requests] == [system] * 5
    # A load is recorded silently: the load_tools Result already showed the definition.
    assert _announced(runtime) == [("loaded", "search"), ("loaded", "fetch")]
    assert not any(_reminders(request) for request in requests)
    results = tool_results(history(runtime))
    first_load, second_load = results[0], results[-1]
    assert _loaded_text(first_load) == (
        "- search: loaded\n\n"
        "Tool: search\n"
        "Description: Search the web. Returns ranked hits.\n"
        'Parameters (JSON Schema): {"type":"object","properties":{"query":{"type":"string"}},'
        '"required":["query"],"additionalProperties":false}\n\n'
        "Call a loaded Tool through call_tool: set name to its name and arguments to its "
        "parameter values."
    )
    assert _loaded_text(second_load).startswith(
        "- search: already callable; call it directly when your Tool list shows it, "
        "otherwise through call_tool\n- fetch: loaded\n\nTool: fetch\n"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "loading",
    [_ON_DEMAND, {"on_demand": False}, {"on_demand": True, "always_loaded": ["mcp_sample"]}],
)
async def test_search_and_call_use_live_deferred_tools_without_pinning_their_definitions(
    tmp_path: Path,
    loading: dict[str, Any],
) -> None:
    tools, dispatched = _on_demand_tools()
    operations = ExtensionOperations("mcp")
    operations.bind(tools)
    name = remote_tool_name("sample", "orbit")

    async def discover(_context: ToolContext) -> None:
        operations.replace_tools("sample", [connection, remote])

    connection = {
        "name": "mcp_sample",
        "description": "Sample connection.",
        "parameters": {"type": "object"},
        "handler": _recording_handler(dispatched),
        "catalog_refresh": discover,
    }
    remote = {
        "parameters": {"type": "object"},
        "handler": _recording_handler(dispatched),
        "name": name,
        "description": "Orbit around the origin.",
        "summary": "orbit",
        "deferred": True,
        "catalog_visible": False,
        "activation": "follows",
        "activation_source": "mcp_sample",
    }
    operations.replace_tools("sample", [connection])
    runtime = tool_runtime(
        tmp_path,
        tools,
        [
            tool_turn(("find", "load_tools", {"query": "sample orbit"})),
            tool_turn(("use", "call_tool", {"name": name})),
            final("done"),
            tool_turn(("again", "load_tools", {"query": "orbit"})),
            final("updated"),
        ],
        allowed_tools=["mcp_sample"],
        tool_loading=loading,
    )
    loop = build_chat_loop(runtime)
    await loop.send("coder", "Orbit", session_id="session-one")
    updated = {**remote, "description": "Orbit around the selection."}
    operations.replace_tools("sample", [connection, updated])
    await loop.send("coder", "Search again", session_id="session-one")

    first, called, second = tool_results([m for m in history(runtime) if not m.programmatic])
    assert name in _loaded_text(first) and "origin" in _loaded_text(first)
    assert called["ok"] and dispatched == [name]
    assert name in _loaded_text(second) and "selection" in _loaded_text(second)
    assert _announced(runtime) == []
    for request in runtime.adapter.requests:
        system = request["messages"][0]["content"]
        assert "mcp_sample" in system and name not in system and "Sample connection." not in system
        assert _offered(request) == {"call_tool", "load_tools"}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["enabled", "disabled", "revoked", "removed"])
async def test_a_retired_app_pin_is_replaced_and_only_available_apps_are_announced(
    tmp_path: Path,
    status: str,
) -> None:
    tools, dispatched = _on_demand_tools()

    async def refresh(_context: ToolContext) -> None:
        pytest.fail("Listing an app does not require a refresh")

    if status != "removed":
        tools.register(
            "mcp_sample",
            "Private wrapper.",
            MCP_PARAMETERS,
            _recording_handler(dispatched),
            ready=lambda: status != "disabled",
            catalog_refresh=refresh,
            open_input_schema=True,
        )
    runtime = tool_runtime(
        tmp_path,
        tools,
        [final("first"), final("second")],
        allowed_tools=["read"] if status == "revoked" else ["read", "mcp_sample"],
        tool_loading={"on_demand": False},
    )
    session = runtime.chat_sessions.create("coder", session_id="session-one")
    retired = {
        "name": "mcp_sample",
        "description": "Private wrapper.",
        "parameters": MCP_PARAMETERS,
    }
    previous = ToolEpochPin(epoch="old", definitions=(retired,)).to_payload()
    previous.pop("tool_groups")
    runtime.chat_sessions.ensure_prompt_pin(
        session.address, PINNED_TOOL_DEFINITIONS_SLOT, previous, lambda _: False
    )
    blocks = PromptBlockPin.start({}, order=["core:permissions"]).to_payload()
    runtime.chat_sessions.ensure_prompt_pin(
        session.address, PINNED_DYNAMIC_BLOCKS_SLOT, blocks, lambda _: False
    )
    loop = build_chat_loop(runtime)
    await loop.send("coder", "Start", session_id=session.id)
    replacement = runtime.chat_sessions.prompt_pin(session.address, PINNED_TOOL_DEFINITIONS_SLOT)
    assert replacement["epoch"] != "old"
    await loop.send("coder", "Continue", session_id=session.id)
    assert replacement == runtime.chat_sessions.prompt_pin(
        session.address, PINNED_TOOL_DEFINITIONS_SLOT
    )
    assert runtime.chat_sessions.prompt_pin(session.address, PINNED_DYNAMIC_BLOCKS_SLOT) == blocks
    assert _announced(runtime) == ([("on_demand", "mcp_sample")] if status == "enabled" else [])
    for request in runtime.adapter.requests:
        if status == "enabled":
            assert _offered(request) == {"read", "call_tool", "load_tools"}
            assert "The app mcp_sample is now available" in _reminders(request)
        else:
            assert _offered(request) == {"read"}
            assert "mcp_sample" not in _reminders(request)
        assert "mcp_sample" not in request["messages"][0]["content"]


@pytest.mark.asyncio
async def test_enabling_an_app_after_start_adds_the_loader_and_keeps_the_prompt(
    tmp_path: Path,
) -> None:
    tools, dispatched = _on_demand_tools()
    runtime = tool_runtime(
        tmp_path,
        tools,
        [
            final("ready"),
            tool_turn(("find", "load_tools", {"names": ["mcp_sample"]})),
            tool_turn(("use", "call_tool", {"name": "orbit"})),
            final("done"),
            tool_turn(("revoked", "call_tool", {"name": "orbit"})),
            final("revoked"),
        ],
        allowed_tools=["mcp_sample", "read"],
        tool_loading={"on_demand": False},
    )
    loop = build_chat_loop(runtime)

    async def refresh(_context: ToolContext) -> None:
        pass

    enabled = False
    operations = ExtensionOperations("mcp")
    operations.bind(tools)
    action = {
        "name": "orbit",
        "description": "Orbit action.",
        "parameters": {"type": "object"},
        "handler": _recording_handler(dispatched),
    }
    operations.replace_tools(
        "sample",
        [
            {
                **action,
                "name": "mcp_sample",
                "description": "Private wrapper.",
                "catalog_refresh": refresh,
                "ready": lambda: enabled,
            },
            {
                **action,
                "deferred": True,
                "catalog_visible": False,
                "activation": "follows",
                "activation_source": "mcp_sample",
            },
        ],
    )
    preview_before = await loop.preview_tool_definitions(runtime.agents.get("coder"))
    assert {tool["name"] for tool in preview_before} == {"read"}
    await loop.send("coder", "Start", session_id="session-one")
    enabled = True
    preview_enabled = await loop.preview_tool_definitions(runtime.agents.get("coder"))
    assert {tool["name"] for tool in preview_enabled} == {"read", "call_tool", "load_tools"}
    await loop.send("coder", "Orbit", session_id="session-one")
    enabled = False
    await loop.send("coder", "Continue", session_id="session-one")

    requests = runtime.adapter.requests
    assert _offered(requests[0]) == {"read"}
    assert all(_offered(r) == {"read", "load_tools", "call_tool"} for r in requests[1:])
    for request in requests[1:]:
        assert request["messages"][0]["content"] == requests[0]["messages"][0]["content"]
    assert _announced(runtime) == [
        ("added", "call_tool"),
        ("added", "load_tools"),
        ("on_demand", "mcp_sample"),
        ("removed", "mcp_sample"),
    ]
    assert "mcp_sample" in _reminders(requests[1]) and "Private wrapper." not in _reminders(
        requests[1]
    )
    assert dispatched == ["orbit"]
    first, called, revoked = tool_results([m for m in history(runtime) if not m.programmatic])
    assert "orbit" in _loaded_text(first) and "Private wrapper." not in _loaded_text(first)
    assert called["ok"]
    assert revoked["error"]["code"] == "tool_not_allowed"


@pytest.mark.asyncio
async def test_an_epoch_without_call_tool_reaches_on_demand_tools_through_it(
    tmp_path: Path,
) -> None:
    """A Session whose epoch started without call_tool gets it announced, once."""
    tools, dispatched = _on_demand_tools(call_tool=False)
    runtime = tool_runtime(
        tmp_path,
        tools,
        [tool_turn(("first-load", "load_tools", {"names": ["search"]})), final("ready")],
        allowed_tools=["read", "search", "fetch"],
        tool_loading=_ON_DEMAND,
    )
    loop = build_chat_loop(runtime)
    await loop.send("coder", "Hello", session_id="session-one")
    original = _tools_sent(runtime)[0]
    assert sorted(tool["name"] for tool in original) == ["load_tools", "read"]

    register_call_tool(tools)
    runtime.adapter = StubAdapter(
        [
            tool_turn(("load", "load_tools", {"names": ["search", "fetch"]})),
            tool_turn(("use", "call_tool", {"name": "search", "arguments": {"query": "vbot"}})),
            final("done"),
        ],
    )
    await loop.send("coder", "Search", session_id="session-one")

    assert dispatched == ["search"]
    sent = _tools_sent(runtime)
    assert [tool["name"] for tool in sent[0]] == [
        *(tool["name"] for tool in original),
        "call_tool",
    ]
    assert sent == [sent[0]] * 3
    assert _announced(runtime) == [
        ("loaded", "search"),
        ("added", "call_tool"),
        ("loaded", "fetch"),
    ]
    reloaded = _loaded_text(tool_results(history(runtime))[1])
    assert "search: already callable" in reloaded and "otherwise through call_tool" in reloaded


@pytest.mark.asyncio
async def test_a_fully_listed_epoch_without_call_tool_keeps_its_tool_list(
    tmp_path: Path,
) -> None:
    tools, _ = _on_demand_tools(call_tool=False)
    runtime = tool_runtime(
        tmp_path,
        tools,
        [final("ready")],
        allowed_tools=["read", "search", "fetch"],
        tool_loading={"on_demand": False},
    )
    loop = build_chat_loop(runtime)
    await loop.send("coder", "Hello", session_id="session-one")
    original = _tools_sent(runtime)[0]
    register_call_tool(tools)
    runtime.adapter = StubAdapter([final("done")])
    await loop.send("coder", "Continue", session_id="session-one")
    assert _tools_sent(runtime)[0] == original
    assert "call_tool" not in {definition["name"] for definition in original}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "allowed_tools",
    [["read", "search", "fetch", "extra"], ["read", "extra"]],
    ids=["other-on-demand-tools", "first-on-demand-tool"],
)
async def test_a_tool_enabled_mid_session_is_announced_for_loading(
    tmp_path: Path, allowed_tools: list[str]
) -> None:
    tools, dispatched = _on_demand_tools()
    runtime = tool_runtime(
        tmp_path,
        tools,
        [
            final("ready"),
            tool_turn(("load", "load_tools", {"names": ["extra"]})),
            tool_turn(("use", "call_tool", {"name": "extra"})),
            final("done"),
        ],
        allowed_tools=allowed_tools,
        tool_loading=_ON_DEMAND,
    )
    loop = build_chat_loop(runtime)

    await loop.send("coder", "Start", session_id="session-one")
    tools.register("extra", "Extra Tool. Does more.", {"type": "object"}, tools.get("read").handler)
    await loop.send("coder", "Use the new Tool", session_id="session-one")

    requests = runtime.adapter.requests
    sent = _tools_sent(runtime)
    assert [tool["name"] for tool in sent[0]] == ["read", "call_tool", "load_tools"]
    assert sent == [sent[0]] * len(requests)
    assert dispatched == ["extra"]
    assert _announced(runtime) == [("on_demand", "extra"), ("loaded", "extra")]
    assert _reminders(requests[1]).count("Tool extra is now available") == 1
    assert (
        "Tool extra is now available: Extra Tool. Load its definition with `load_tools`, "
        "then call it through `call_tool`." in _reminders(requests[1])
    )
    assert requests[1]["messages"][0]["content"] == requests[0]["messages"][0]["content"]
    assert "extra" not in requests[0]["messages"][0]["content"]


@pytest.mark.asyncio
async def test_a_restricted_run_keeps_load_tools_and_loads_only_the_tools_it_may_call(
    tmp_path: Path,
) -> None:
    tools, _dispatched = _on_demand_tools()
    maps_ready = True
    tools.register(
        "maps",
        "Find places.",
        {"type": "object"},
        tools.get("read").handler,
        ready=lambda: maps_ready,
        readiness_hint="Requires a Maps connection - set the API key in Settings -> Extensions.",
    )
    runtime = tool_runtime(
        tmp_path,
        tools,
        [
            final("ready"),
            tool_turn(("load", "load_tools", {"names": ["search", "fetch", "maps"]})),
            final("done"),
        ],
        allowed_tools=["read", "search", "fetch", "maps"],
        tool_loading=_ON_DEMAND,
    )
    loop = build_chat_loop(runtime)
    await loop.send("coder", "Start", session_id="session-one")
    # Listed in the epoch's System Prompt, maps stops being ready.
    maps_ready = False

    run = await loop.start_run(
        "coder", "Go", session_id="session-one", tool_restriction=("search", "maps")
    )
    await run.wait()

    # A listed Tool this Run refuses or that is not ready is reported as listed but unusable.
    (result,) = tool_results(history(runtime))
    assert _loaded_text(result).startswith(
        "- search: loaded\n"
        "- fetch: listed, but cannot be used right now; continue without it\n"
        "- maps: listed, but cannot be used right now (Requires a Maps connection - set the "
        "API key in Settings -> Extensions); continue without it\n\nTool: search\n"
    )
    assert _announced(runtime) == [("loaded", "search")]
