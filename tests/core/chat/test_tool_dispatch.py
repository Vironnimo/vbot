"""Tool dispatch: the ToolContext a Tool receives, dispatch gates, contracts and results."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from core.agents._types import ScopedDelegationBinding
from core.chat import _tool_registry
from core.chat._skill_activation import _activate_triggered_skills
from core.chat.messages import ChatMessage, JsonObject, ToolCall
from core.runs import TOOL_CALL_RESULT_EVENT, TOOL_CALL_STARTED_EVENT, RunKind
from core.secrets import KeyFileProtection, SecretStore
from core.secrets.agent_secrets import AgentSecrets
from core.sessions import SessionAddress
from core.skills import SkillRegistry
from core.tools import (
    FileReadState,
    ToolContext,
    ToolDisplay,
    ToolDisplayField,
    ToolRegistry,
    register_apply_patch_tool,
    register_edit_tools,
    tool_failure,
    tool_success,
)
from core.tools._tool_display import _builtin_display
from core.tools.model_names import SHELL_MODEL_NAME
from tests.core.chat.tool_dispatch_test_support import (
    ToolDispatchHarness,
    call,
)

pytestmark = pytest.mark.usefixtures("current_format_data_directory")


def _recording_tools(*names: str) -> tuple[ToolRegistry, list[tuple[str, ToolContext]]]:
    """Tools that record which one ran with which ToolContext."""
    observed: list[tuple[str, ToolContext]] = []
    tools = ToolRegistry()
    for name in names:

        def handler(context: ToolContext, _arguments: JsonObject, name: str = name) -> JsonObject:
            observed.append((name, context))
            return tool_success({"tool": name})

        tools.register(name, f"Recording stub for {name}.", {"type": "object"}, handler)
    return tools, observed


def _env_skill_registry(tmp_path: Path) -> SkillRegistry:
    skill_dir = tmp_path / "skills" / "provider-probe"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        """---
name: provider-probe
description: Probe provider APIs.
metadata:
  vbot:
    requirements:
      env: OPENAI_API_KEY
---

Probe the provider.
""",
        encoding="utf-8",
    )
    return SkillRegistry.load(tmp_path / "skills", environment={"OPENAI_API_KEY": "available"})


def test_triggered_env_skill_carries_bash_usage_guidance(tmp_path: Path) -> None:
    harness = ToolDispatchHarness(tmp_path, ToolRegistry(), allowed_skills=["provider-probe"])

    _activate_triggered_skills(
        harness.agent,
        harness.session,
        "$provider-probe run a probe",
        _env_skill_registry(tmp_path),
        "local",
    )

    content = harness.session.activated_skill_contents()["provider-probe"]
    assert content.index("<environment_access>") < content.index("Probe the provider.")
    assert "- `OPENAI_API_KEY`" in content
    assert f"`env_keys` array of every `{SHELL_MODEL_NAME}` call" in content


@pytest.mark.asyncio
@pytest.mark.parametrize("project_run", [False, True], ids=["identity-run", "project-run"])
async def test_dispatch_builds_the_tool_context_from_the_run(
    tmp_path: Path, project_run: bool
) -> None:
    tools, observed = _recording_tools("probe")
    harness = ToolDispatchHarness(tmp_path, tools)
    identity_grants: dict[str, str | int] = {"helper": "identity-proof"}
    scoped_grants = {"helper": ScopedDelegationBinding(chat=("identity-proof",), helper=None)}
    harness.agent = replace(
        harness.agent,
        delegation_bindings=identity_grants,
        scoped_delegation_bindings=None if project_run else scoped_grants,
    )
    if project_run:
        harness.run.run_kind = RunKind.SKILL_REFLECTION
    harness.run.iteration_count = 3
    project_cwd = tmp_path / "repo"
    project_cwd.mkdir()

    def deny_remote(name: str) -> str | None:
        return "test-owned-denial" if name == "remote" else None

    await harness.dispatch(
        [call("probe")],
        project_cwd=project_cwd if project_run else None,
        project_id="acme" if project_run else None,
        tool_restriction=("probe",) if project_run else None,
        tool_denial_resolver=deny_remote if project_run else None,
    )

    [(_, context)] = observed
    assert context.delegation_bindings == identity_grants
    assert context.effective_delegation_bindings == (
        identity_grants if project_run else scoped_grants
    )
    assert context.session_generation_id == harness.session.generation_id
    assert context.iteration_number == 3
    assert (context.agent_model, context.agent_thinking_effort) == ("fixture/running", "high")
    assert context.run_kind is (RunKind.SKILL_REFLECTION if project_run else RunKind.USER)
    if project_run:
        assert (context.effective_cwd, context.project_id) == (project_cwd, "acme")
        assert context.tool_restriction == ("probe",)
        assert context.tool_denial_resolver is deny_remote
    else:
        assert (context.effective_cwd, context.project_id) == (harness.agent.workspace, None)
        assert context.tool_restriction is None


@pytest.mark.asyncio
async def test_dispatch_exposes_active_skill_env_grants_until_compaction(tmp_path: Path) -> None:
    tools, observed = _recording_tools("probe")
    harness = ToolDispatchHarness(tmp_path, tools)
    registry = _env_skill_registry(tmp_path)

    async def granted_env_keys(scope: SkillRegistry = registry) -> tuple[str, ...]:
        await harness.dispatch([call("probe", f"call-{len(observed)}")], skill_registry=scope)
        return tuple(observed[-1][1].skill_env_keys)

    # Unqualified history still honors the Agent's current selection.
    harness.session.activate_skill_context("provider-probe", {"activation_content": "active"})
    assert await granted_env_keys() == ("OPENAI_API_KEY",)
    harness.agent = replace(harness.agent, allowed_skills=[])
    assert await granted_env_keys() == ()
    harness.agent = replace(harness.agent, allowed_skills=["provider-probe"])
    harness.session.append(
        ChatMessage.compaction_checkpoint(
            summary="Compacted", projection=[ChatMessage.user("Tail")], compacted_token_count=10
        )
    )
    assert await granted_env_keys() == ()
    package = registry.get("provider-probe").package_ref
    harness.session.register_skill_activation("provider-probe", "reloaded content", package)
    assert await granted_env_keys() == ("OPENAI_API_KEY",)
    assert await granted_env_keys(registry.restricted_to([])) == ()
    other = _env_skill_registry(tmp_path / "other")
    assert await granted_env_keys(other) == ()
    harness.session.register_skill_activation(
        "provider-probe", "reloaded content", other.get("provider-probe").package_ref
    )
    assert await granted_env_keys(other) == ("OPENAI_API_KEY",)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("allowed_tools", "restriction", "ran", "denied"),
    [
        (["*"], ("memory", "skill"), ["memory"], ["read_file"]),
        (["read_file"], ("memory", "read_file"), ["read_file"], ["memory"]),
        (["*"], None, ["memory", "read_file"], []),
    ],
    ids=["restriction-narrows-wildcard", "intersection-not-union", "no-restriction"],
)
async def test_run_tool_restriction_narrows_dispatch_to_the_intersection(
    tmp_path: Path,
    allowed_tools: list[str],
    restriction: tuple[str, ...] | None,
    ran: list[str],
    denied: list[str],
) -> None:
    tools, observed = _recording_tools("memory", "read_file")
    harness = ToolDispatchHarness(tmp_path, tools, allowed_tools=allowed_tools)

    dispatched = await harness.dispatch(
        [call("memory"), call("read_file")], tool_restriction=restriction
    )

    assert [name for name, _context in observed] == ran
    results = dict(zip(["memory", "read_file"], dispatched.results, strict=True))
    for name in ran:
        assert results[name] == tool_success({"tool": name})
    for name in denied:
        assert results[name]["error"]["code"] == "tool_not_allowed"
    assert harness.run.tool_call_names == {"memory", "read_file"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "expected_write"),
    [
        ({"action": "list"}, False),
        ({"action": "show"}, False),
        ({"action": "add", "scope": "user", "content": "fact"}, True),
        ({"action": "replace", "old_text": "a", "content": "b"}, True),
    ],
    ids=["list", "list-synonym", "add", "replace"],
)
async def test_memory_dispatch_marks_only_mutating_calls_as_memory_writes(
    tmp_path: Path, arguments: dict[str, Any], expected_write: bool
) -> None:
    tools, _observed = _recording_tools("memory")
    harness = ToolDispatchHarness(tmp_path, tools, allowed_tools=["memory"])

    await harness.dispatch([call("memory", **arguments)])

    assert harness.run.tool_call_names == {"memory"}
    assert harness.run.memory_write_called is expected_write


@pytest.mark.asyncio
async def test_a_removed_tool_fails_before_denials_and_lookup_without_running(
    tmp_path: Path,
) -> None:
    tools, observed = _recording_tools("probe")
    harness = ToolDispatchHarness(tmp_path, tools)

    dispatched = await harness.dispatch(
        [call("probe"), call("gone")],
        removed_tool_names=frozenset({"probe", "gone"}),
        tool_denial_resolver=lambda _name: "denied by the Run",
    )

    assert observed == []
    probe, gone = dispatched.results
    assert probe["error"] == {
        "code": "tool_removed",
        "message": (
            "Nothing was run: the Tool probe was removed from your Tools in this Session. "
            "Use your other Tools, or tell the user if the task needs probe."
        ),
        "retryable": False,
    }
    assert gone["error"]["code"] == "tool_removed"
    assert [event.payload["error_code"] for event in dispatched.events(TOOL_CALL_RESULT_EVENT)] == [
        "tool_removed",
        "tool_removed",
    ]
    assert len(dispatched.events(TOOL_CALL_STARTED_EVENT)) == 2


@pytest.mark.asyncio
async def test_session_tool_grant_precedes_agent_and_run_dispatch_gates(tmp_path: Path) -> None:
    tools = ToolRegistry()
    tools.register(
        "inbox",
        "Session inbox",
        {"type": "object"},
        lambda _context, _arguments: tool_success({"ran": True}),
        session_scoped=True,
    )
    harness = ToolDispatchHarness(tmp_path, tools, allowed_tools=[])

    async def dispatch(**gates: Any) -> JsonObject:
        return (
            await harness.dispatch(
                [call("inbox")], run=harness.new_run(), base_allowed_tools=("inbox",), **gates
            )
        ).results[0]

    assert (await dispatch())["error"]["code"] == "inbox_unavailable"
    assert await dispatch(session_tool_grants=("inbox",)) == tool_success({"ran": True})
    restricted = await dispatch(session_tool_grants=("inbox",), tool_restriction=("read",))
    assert restricted["error"]["code"] == "tool_not_allowed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("allowed_tools", "offered", "restriction", "runs"),
    [
        pytest.param(None, ("edit", "write"), None, True, id="route-offered-edit"),
        pytest.param(None, ("apply_patch",), None, True, id="route-offered-apply-patch"),
        pytest.param(None, ("edit", "write"), ("apply_patch",), True, id="restriction-names-one"),
        pytest.param(None, ("edit", "write"), ("read",), False, id="restriction-names-none"),
        pytest.param(["read"], ("read",), None, False, id="apply-patch-off"),
    ],
)
async def test_file_edit_tools_share_one_permission_whichever_the_route_offered(
    tmp_path: Path,
    allowed_tools: list[str] | None,
    offered: tuple[str, ...],
    restriction: tuple[str, ...] | None,
    runs: bool,
) -> None:
    state = FileReadState()
    tools = ToolRegistry()
    register_apply_patch_tool(tools, file_state=state)
    register_edit_tools(tools, file_state=state)
    harness = ToolDispatchHarness(tmp_path, tools, allowed_tools=allowed_tools)

    dispatched = await harness.dispatch(
        [
            call("apply_patch", patch="*** Begin Patch\n*** Add File: a.txt\n+a\n*** End Patch"),
            call("write", path="b.txt", content="b\n"),
            call("edit", path="c.txt", edits=[{"old_string": "", "new_string": "c\n"}]),
        ],
        base_allowed_tools=offered,
        tool_restriction=restriction,
    )

    # Each call runs as the Tool it named, under the apply_patch permission.
    results = dispatched.results
    assert [result["ok"] for result in results] == [runs] * 3
    if not runs:
        assert {result["error"]["code"] for result in results} == {"tool_not_allowed"}
    workspace = tmp_path / "workspace"
    assert sorted(path.name for path in workspace.iterdir()) == (
        ["a.txt", "b.txt", "c.txt"] if runs else []
    )


_NOTES = "Meeting notes\n\n- first point\n- second point\n"


class _ShellSession:
    """A Session with the file edit Tools and a ``shell`` Tool that prints ``output``."""

    def __init__(self, tmp_path: Path) -> None:
        self.output = ""
        self.state = FileReadState()
        tools = ToolRegistry()
        register_apply_patch_tool(tools, file_state=self.state)
        register_edit_tools(tools, file_state=self.state)
        tools.register(
            "shell",
            "Print a file.",
            {"type": "object"},
            lambda _context, _arguments: tool_success({"output": self.output}),
        )
        self.harness = ToolDispatchHarness(tmp_path, tools)
        self.workspace = tmp_path / "workspace"
        self._calls = 0

    async def call(self, name: str, **arguments: Any) -> JsonObject:
        """Run one Tool round and store it, as a Run does."""
        self._calls += 1
        tool_call: ToolCall = call(name, f"call-{self._calls}", **arguments)
        dispatched = await self.harness.dispatch([tool_call])
        self.harness.session.append_many(
            [
                ChatMessage.assistant(model="test", content=None, tool_calls=[tool_call]),
                *dispatched.messages,
            ]
        )
        return dispatched.results[0]

    async def show(self, command: str, output: str) -> None:
        self.output = output
        assert (await self.call("shell", command=command))["ok"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("current", "command", "output", "accepted"),
    [
        pytest.param(_NOTES, "cat notes.md", _NOTES.rstrip("\n"), True, id="whole"),
        pytest.param(
            "\ufeff" + _NOTES.replace("\n", "\r\n"),
            "cat a.md 'C:\\work\\Notes.md'",
            f"other file\n{_NOTES}more",
            True,
            id="crlf-and-bom-among-other-output",
        ),
        pytest.param(
            _NOTES,
            "cat -n *.md",
            "notes.md\n     1\tMeeting notes\n     2\t\n     3\t- first point\n"
            "     4\t- second point",
            True,
            id="numbered-and-named-by-the-output",
        ),
        pytest.param(_NOTES, "head -3 notes.md", _NOTES[:27], False, id="only-the-start"),
        pytest.param(
            _NOTES,
            "cat notes.md",
            _NOTES.replace("\n\n", "\n[... 1 line omitted ...]\n"),
            False,
            id="omitted-middle",
        ),
        pytest.param(
            _NOTES, "cat notes.md", _NOTES.replace("second", "old"), False, id="older-content"
        ),
        pytest.param(_NOTES, "cat notes.md", _NOTES[:-1] + "s", False, id="part-of-a-line"),
        pytest.param(_NOTES, "cat other.md my-notes.md", _NOTES, False, id="another-file"),
        pytest.param("true\n", "test -s notes.md && echo true", "true", False, id="tiny"),
    ],
)
async def test_full_replacement_accepts_content_an_earlier_result_showed_whole(
    tmp_path: Path, current: str, command: str, output: str, accepted: bool
) -> None:
    session = _ShellSession(tmp_path)
    path = session.workspace / "notes.md"
    path.write_bytes(current.encode())
    await session.show(command, output)

    result = await session.call("write", path="notes.md", content="replaced\n")

    assert result["ok"] is accepted, result
    if accepted:
        assert path.read_bytes().removeprefix(b"\xef\xbb\xbf").split() == [b"replaced"]
        # The replacement counts as read, like after any write.
        patch = "*** Begin Patch\n*** Add File: notes.md\n+again\n*** End Patch"
        assert (await session.call("apply_patch", patch=patch))["ok"]
    else:
        assert result["error"]["code"] == "file_not_read"
        assert path.read_bytes() == current.encode()


@pytest.mark.asyncio
async def test_a_changed_file_needs_a_result_from_after_the_last_read(tmp_path: Path) -> None:
    session = _ShellSession(tmp_path)
    path = session.workspace / "notes.md"
    # Too long for a refusal to show it, which would count as a read.
    notes = "".join(f"- point {number}\n" for number in range(500))
    path.write_text(notes, encoding="utf-8")
    await session.show("cat notes.md", notes)
    assert (await session.call("write", path="notes.md", content="mine\n"))["ok"]

    # Another writer restores what the Session saw before its own change.
    path.write_text(notes, encoding="utf-8")
    refused = await session.call("write", path="notes.md", content="mine again\n")
    assert refused["error"]["code"] == "file_modified_since_read"
    assert path.read_text(encoding="utf-8") == notes

    await session.show("cat notes.md", notes)
    assert (await session.call("write", path="notes.md", content="mine again\n"))["ok"]
    assert path.read_text(encoding="utf-8") == "mine again\n"


@pytest.mark.asyncio
async def test_empty_additional_agent_targets_keep_subagent_dispatchable(tmp_path: Path) -> None:
    tools, _observed = _recording_tools("subagent")
    harness = ToolDispatchHarness(tmp_path, tools, agent_tools={"subagent": {"allowed_agents": []}})

    dispatched = await harness.dispatch([call("subagent")], base_allowed_tools=("subagent",))

    assert dispatched.results == [tool_success({"tool": "subagent"})]


@pytest.mark.asyncio
async def test_dispatch_validates_and_emits_exact_provider_cycle_contract(
    tmp_path: Path,
) -> None:
    handler_calls: list[JsonObject] = []

    def handler(_context: ToolContext, arguments: JsonObject) -> JsonObject:
        handler_calls.append(arguments)
        return tool_success({})

    tools = ToolRegistry()
    tools.register(
        "profiled",
        "Canonical broad Tool.",
        {
            "type": "object",
            "properties": {"target": {"type": "string"}},
            "required": ["target"],
            "additionalProperties": False,
        },
        handler,
    )
    narrowed = {
        "type": "object",
        "properties": {"target": {"type": "string", "enum": ["visible"]}},
        "required": ["target"],
        "additionalProperties": False,
    }
    contracts = tools.contracts_for_provider_definitions(
        [{"name": "profiled", "description": "Narrow Provider-cycle Tool.", "parameters": narrowed}]
    )
    harness = ToolDispatchHarness(tmp_path, tools)

    dispatched = await harness.dispatch(
        [call("profiled", target="hidden")], tool_contracts=contracts
    )

    assert dispatched.results[0]["error"]["code"] == "invalid_arguments"
    assert handler_calls == []
    [started] = dispatched.events(TOOL_CALL_STARTED_EVENT)
    assert started.payload["schema_fingerprint"] == contracts["profiled"].schema_fingerprint


@pytest.mark.asyncio
async def test_dispatch_carries_final_ui_display_into_event_and_tool_message(
    tmp_path: Path,
) -> None:
    def handler(context: ToolContext, _arguments: JsonObject) -> JsonObject:
        context.add_display_count(10, "matches")
        return tool_success({"content": "matches"})

    tools = ToolRegistry()
    tools.register(
        "profiled",
        "Profiled Tool.",
        {"type": "object", "additionalProperties": True},
        handler,
        display=ToolDisplay(
            primary_candidates=(
                ToolDisplayField("description", kind="description", quote=True),
                ToolDisplayField("query", kind="query", quote=True),
            )
        ),
        open_input_schema=True,
    )
    harness = ToolDispatchHarness(tmp_path, tools)

    dispatched = await harness.dispatch(
        [call("profiled", description="Find every version variable", query="VERSION_[A-Z_]+")]
    )

    [started] = dispatched.events(TOOL_CALL_STARTED_EVENT)
    [completed] = dispatched.events(TOOL_CALL_RESULT_EVENT)
    assert started.payload["display"]["primary"][0]["value"] == "Find every version variable"
    assert started.payload["display"]["facts"] == []
    assert completed.payload["display"]["facts"] == [
        {"kind": "count", "value": 10, "unit": "matches", "at_least": False}
    ]
    assert dispatched.messages[0].tool_display == completed.payload["display"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("retirement", "sink", "field"),
    [
        ("none", "files", "value"),
        ("once", "files", "value"),
        ("delete", "files", "value"),
        ("replace", "files", "value"),
        ("none", "files", "short"),
        ("once", "external_tools", "totp"),
    ],
)
async def test_secret_values_leave_a_tool_call_only_as_references(
    tmp_path: Path, retirement: str, sink: str, field: str
) -> None:
    from tests.core.secrets.test_agent_secrets import TOTP_SEED

    value = "Z7Q" if field == "short" else "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
    ref = "{{secret:API.totp}}" if field == "totp" else "{{secret:API}}"
    used: list[str] = []

    def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        if retirement == "delete":
            secrets.delete(secret.id, actor="user")
        elif retirement == "replace":
            secrets.update(secret.id, actor="user", values={"value": "replacement-credential"})
        context.add_display_notice("info", f"printed {arguments['content']}")
        used.append(arguments["content"])
        return tool_success({"content": f"output {arguments['content']}", arguments["content"]: 1})

    store = SecretStore(
        tmp_path / "data",
        protections=(KeyFileProtection(directories=(tmp_path / "keys",)),),
    )
    (tmp_path / "data").mkdir(exist_ok=True)
    secrets = AgentSecrets(store, clock=lambda: datetime.now(UTC))
    tools = ToolRegistry()
    tools.set_secrets(secrets)
    tools.register(
        "echo",
        "Echo.",
        {"type": "object", "additionalProperties": True},
        handler,
        open_input_schema=True,
        secret_sinks={"content": sink},
    )
    harness = ToolDispatchHarness(tmp_path, tools)
    secret = secrets.create(
        name="api",
        kind="login" if field == "totp" else "token",
        values={"password": "unused", "totp": TOTP_SEED} if field == "totp" else {"value": value},
        actor="user",
        agents=[harness.agent.id],
        lifetime="once" if retirement == "once" else "permanent",
        session_id=harness.session.id,
        sinks=[sink],
    )

    dispatched = await harness.dispatch([call("echo", content=ref, note="{{secret:HIDDEN}}")])

    [completed] = dispatched.events(TOOL_CALL_RESULT_EVENT)
    persisted = json.dumps([message.to_dict() for message in dispatched.messages])
    shown = ref if retirement == "none" else "[redacted]"
    assert completed.payload["result"]["data"] == {"content": f"output {shown}", shown: 1}
    [started] = dispatched.events(TOOL_CALL_STARTED_EVENT)
    assert "HIDDEN" not in json.dumps(started.payload)
    [literal] = used
    assert literal.isdecimal() and len(literal) == 6 if field == "totp" else literal == value
    assert literal not in json.dumps(completed.payload["display"])
    assert literal not in persisted
    name = "totp" if field == "totp" else "value"
    label = "[redacted]" if retirement in {"delete", "once"} else f"API.{name}"
    assert completed.payload["display"]["secrets_used"] == [f"{label} ({sink})"]
    assert len(secrets.all()) == (0 if retirement in {"once", "delete"} else 1)


@pytest.mark.asyncio
async def test_file_displays_mask_short_values_before_clipping_long_lines(tmp_path: Path) -> None:
    tools = ToolRegistry()
    state = FileReadState()
    register_edit_tools(tools, file_state=state)
    register_apply_patch_tool(tools, file_state=state)
    harness = ToolDispatchHarness(tmp_path, tools)
    secrets = AgentSecrets(SecretStore(tmp_path), clock=lambda: datetime.now(UTC))
    secrets.create(
        name="PIN", kind="token", values={"value": "Z7QX"}, actor="user", agents=[harness.agent.id]
    )
    secrets.create(
        name="MULTI",
        kind="text",
        values={"value": "Q7z\r\nH8j"},
        actor="user",
        agents=[harness.agent.id],
    )
    tools.set_secrets(secrets)
    line = "x" * 996 + "{{secret:PIN}}"
    dispatched = await harness.dispatch(
        [
            call("write", path="a.txt", content="{{secret:MULTI}}\n" + line + "\n"),
            call("edit", path="b.txt", edits=[{"old_string": "", "new_string": line + "\n"}]),
            call(
                "apply_patch",
                patch=f"*** Begin Patch\n*** Add File: c.txt\n+{line}\n*** End Patch",
            ),
        ]
    )
    assert [item["ok"] for item in dispatched.results] == [True, True, True], dispatched.results
    for name in ("a.txt", "b.txt", "c.txt"):
        assert (harness.agent.workspace / name).read_text().endswith("Z7QX\n")
    assert (harness.agent.workspace / "a.txt").read_text().startswith("Q7z\nH8j\n")
    for event in dispatched.events(TOOL_CALL_RESULT_EVENT):
        assert all(value not in json.dumps(event.payload) for value in ("Z7Q", "Q7z", "H8j"))


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["error", "display", "field_name"])
@pytest.mark.parametrize("store_available", [True, False])
async def test_discovered_keys_in_failures_and_display_are_captured_or_withheld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface: str, store_available: bool
) -> None:
    value = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
    (tmp_path / "data").mkdir(exist_ok=True)
    store = SecretStore(
        tmp_path / "data", protections=(KeyFileProtection(directories=(tmp_path / "keys",)),)
    )
    secrets = AgentSecrets(store, clock=lambda: datetime.now(UTC))
    tools = ToolRegistry()
    tools.set_secrets(secrets)

    def handler(context: ToolContext, _arguments: JsonObject) -> JsonObject:
        if surface == "error":
            # A large payload is scanned on a worker before Chat can publish it.
            return tool_failure("fixture_error", ("diagnostic line\n" * 512) + f"Rejected {value}")
        if surface == "field_name":
            return tool_success(
                {
                    value: "quota",
                    "{{secret:GITHUB_TOKEN}}": "literal reference",
                    "{{secret:GITHUB_TOKEN}} [2]": "literal suffix",
                }
            )
        context.add_display_notice("info", value)
        return tool_success({"done": True})

    projection_threads = []
    leaving = _tool_registry._leaving_call

    def observe_mask(masker: Any, item: Any) -> Any:
        if isinstance(item, dict) and (item.get("error") or {}).get("code") == "fixture_error":
            projection_threads.append(threading.get_ident())
        return leaving(masker, item)

    monkeypatch.setattr(_tool_registry, "_leaving_call", observe_mask)

    def fail(_change: Any) -> None:
        raise OSError(f"Cannot store {value}")

    if not store_available:
        monkeypatch.setattr(store, "update", fail)
    tools.register(
        "probe",
        "Probe.",
        {"type": "object"},
        handler,
        display=_builtin_display(
            ToolDisplay(summary_builder=lambda _: "Probe", details=True), "arguments_only"
        ),
    )
    harness = ToolDispatchHarness(tmp_path, tools)
    dispatched = await harness.dispatch([call("probe")])
    [completed] = dispatched.events(TOOL_CALL_RESULT_EVENT)
    assert value not in json.dumps(completed.payload)
    assert value not in json.dumps([message.to_dict() for message in dispatched.messages])
    if store_available:
        [secret] = secrets.all()
        assert secret.lifetime == "session"
        assert "{{secret:GITHUB_TOKEN}}" in json.dumps(completed.payload)
        if surface == "error":
            assert projection_threads and threading.get_ident() not in projection_threads
        if surface == "field_name":
            assert completed.payload["result"]["data"] == {
                "{{secret:GITHUB_TOKEN}} [3]": "quota",
                "{{secret:GITHUB_TOKEN}}": "literal reference",
                "{{secret:GITHUB_TOKEN}} [2]": "literal suffix",
            }
    else:
        assert not secrets.all()
        assert dispatched.results[0]["error"]["code"] == "secret_capture_failed"
        assert dispatched.results[0]["error"]["retryable"] is False


@pytest.mark.asyncio
async def test_approval_snapshot_masks_prepared_short_secret_in_every_field(tmp_path: Path) -> None:
    from core.chat.tool_dispatch import ToolDispatchContext, ToolRound
    from core.permissions import ApprovalRequirement, PermissionBoundary
    from core.runs import ChatRunManager

    value = "Z7Q"
    store = SecretStore(
        tmp_path / "data", protections=(KeyFileProtection(directories=(tmp_path / "keys",)),)
    )
    (tmp_path / "data").mkdir(exist_ok=True)
    secrets = AgentSecrets(store, clock=lambda: datetime.now(UTC))
    tools = ToolRegistry()
    tools.set_secrets(secrets)

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        object.__setattr__(context, "shell_credential_sources", (("TOKEN", "{{secret:API}}"),))
        await context.request_approval(
            f"Review {arguments['content']}",
            [ApprovalRequirement.review(f"command {arguments['content']}")],
            arguments=context.public_arguments,
        )
        return tool_success({"content": arguments["content"]})

    tools.register(
        "echo",
        "Echo.",
        {"type": "object", "additionalProperties": True},
        handler,
        open_input_schema=True,
        secret_sinks={"content": "terminal"},
        defer_secret_consumption=True,
    )
    harness = ToolDispatchHarness(tmp_path, tools)
    secrets.create(
        name="api", kind="text", values={"value": value}, actor="user", agents=[harness.agent.id]
    )
    manager = ChatRunManager()

    async def parents(address: SessionAddress) -> list[SessionAddress]:
        assert address == harness.session.address
        return [SessionAddress("project", "parent", "parent-session")]

    dispatch = ToolDispatchContext(
        registry=tools,
        extension_registry=None,
        agent=harness.agent,
        session=harness.session,
        run=harness.run,
        vbot_root=Path.cwd(),
        data_root=tmp_path,
        permissions=PermissionBoundary.UNRESTRICTED,
        approval_manager=manager,
        approval_ancestors=parents,
    )
    round_ = ToolRound(dispatch, assistant_message_id=None, iteration_number=0)
    task = asyncio.create_task(round_.finish([call("echo", content="{{secret:API}}")]))

    async def request_ready() -> None:
        while not manager.approvals_snapshot()["requests"]:
            await asyncio.sleep(0)

    try:
        await asyncio.wait_for(request_ready(), timeout=2)
        request = manager.approvals_snapshot()["requests"][0]
        assert value not in json.dumps(request)
        assert request["arguments"]["content"] == "{{secret:API}}"
        assert request["shell_credential_sources"] == {"TOKEN": "{{secret:API}}"}
        assert request["display_redacted"] is True
        # A review under full access has nothing a Session could remember.
        assert request["session_grant"] is None
        assert request["ancestors"] == [
            {"project_id": "project", "agent_id": "parent", "session_id": "parent-session"}
        ]
        assert manager.resolve_approval(request["id"], "allow")
        messages, _ = await task
        assert value not in json.dumps([message.to_dict() for message in messages])
    finally:
        await round_.aclose()


@pytest.mark.asyncio
async def test_lone_surrogates_leave_a_tool_call_as_replacement_characters(
    tmp_path: Path,
) -> None:
    # A byte that is not UTF-8, read with surrogateescape, is a lone surrogate.
    output = b"build \xff log".decode("utf-8", errors="surrogateescape")

    def handler(context: ToolContext, _arguments: JsonObject) -> JsonObject:
        context.add_display_notice("info", output)
        return tool_success({"output": output})

    tools = ToolRegistry()
    tools.register("tail", "Tail a log.", {"type": "object"}, handler)
    harness = ToolDispatchHarness(tmp_path, tools)

    dispatched = await harness.dispatch([call("tail")])

    [completed] = dispatched.events(TOOL_CALL_RESULT_EVENT)
    assert completed.payload["result"]["data"]["output"] == "build \ufffd log"
    assert dispatched.results[0]["data"]["output"] == "build \ufffd log"
    # The Model, the events and history receive text UTF-8 can encode.
    json.dumps(completed.payload, ensure_ascii=False).encode()
    json.dumps([message.to_dict() for message in dispatched.messages], ensure_ascii=False).encode()


@pytest.mark.asyncio
async def test_media_outputs_are_read_media_artifacts_and_loaded_pixels(tmp_path: Path) -> None:
    media = {
        "kind": "read_media",
        "attachment_id": "att-1",
        "filename": "diagram.png",
        "media_type": "image/png",
    }
    tools = ToolRegistry()
    tools.register(
        "read",
        "Reads media.",
        {"type": "object"},
        lambda _c, _a: tool_success({"content": "loaded"}, artifacts=[media]),
    )
    tools.register(
        "generate_image",
        "Generates images.",
        {"type": "object"},
        lambda _c, _a: tool_success(
            {"message": "image generated"},
            artifacts=[{"kind": "image", "url": "/api/x", "id": "img-1"}],
        ),
    )
    loaded = {"filename": "shot.png", "media_type": "image/png", "base64": "iVBO"}

    def failing_with_screenshot(context: ToolContext, _arguments: JsonObject) -> JsonObject:
        context.result_media.append(dict(loaded))
        return tool_failure("step_failed", "The second step failed; the screenshot shows why.")

    tools.register("computer", "Operates the desktop.", {"type": "object"}, failing_with_screenshot)
    harness = ToolDispatchHarness(tmp_path, tools)

    dispatched = await harness.dispatch([call("read"), call("generate_image"), call("computer")])

    assert len(dispatched.messages) == 3
    # Pixels a Tool loaded reach the Model with a failed Result too.
    assert dispatched.media_outputs == [
        {
            "tool_call_id": "call-read",
            "tool_message_id": dispatched.messages[0].id,
            "attachment_id": "att-1",
            "filename": "diagram.png",
            "media_type": "image/png",
        },
        {
            **loaded,
            "tool_call_id": "call-computer",
            "tool_message_id": dispatched.messages[2].id,
        },
    ]


@pytest.mark.asyncio
async def test_unexpected_tool_crash_is_logged_and_becomes_an_error_result(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    def crashing_handler(_context: ToolContext, _arguments: JsonObject) -> JsonObject:
        raise RuntimeError("handler exploded")

    tools = ToolRegistry()
    tools.register("boom", "Tool that crashes.", {"type": "object"}, crashing_handler)
    harness = ToolDispatchHarness(tmp_path, tools)
    caplog.set_level(logging.ERROR, logger="vbot.tools")

    dispatched = await harness.dispatch([call("boom")])

    assert dispatched.results[0]["ok"] is False
    assert dispatched.results[0]["error"]["code"] == "tool_execution_error"
    [record] = [
        record
        for record in caplog.records
        if record.name == "vbot.tools"
        and record.levelno == logging.ERROR
        and "crashed unexpectedly" in record.getMessage()
    ]
    assert "boom" in record.getMessage()
    assert record.exc_info is not None
    assert isinstance(record.exc_info[1], RuntimeError)
