"""Prompt Tool, Skill, and extension block tests."""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast

import pytest

from core.memory import (
    MEMORY_PROMPT_MODE_AGENT_USER,
    MEMORY_PROMPT_MODE_OFF,
    MemoryPromptMode,
    MemoryService,
)
from core.projects import ProjectStore
from core.prompts.blocks import BlockDefinition, LayoutEntry
from core.subagents import SubAgentPromptTarget
from core.tools import ToolAccess, ToolRegistry, model_names, tool_success
from core.tools.call_tool import register_call_tool
from core.tools.command_manager import CommandManager
from core.tools.file_state import FileReadState
from core.tools.load_tools import register_load_tools_tool
from core.tools.memory import register_memory_tool
from core.tools.project import register_project_tool
from core.tools.shell import register_shell_tool
from core.tools.subagent import (
    TARGET_CHOICE_RULE,
    TARGET_DESCRIPTION_MAX_CHARACTERS,
    register_subagent_tools,
)
from core.tools.tools import ToolPromptBlockRegistry
from core.utils.paths import model_path
from tests.core.prompts.prompts_test_support import (
    StubBlockStore,
    StubSkill,
    StubSkills,
    StubTools,
    _agent,
    _manager,
)
from tests.core.prompts.prompts_test_support import workspace as workspace

_TOOLS_LIST_ON = StubBlockStore(
    layouts={"default": [LayoutEntry(id="core:tools_list", enabled=True, source="core")]}
)


@pytest.mark.parametrize(
    ("mode", "names"),
    [
        (MEMORY_PROMPT_MODE_AGENT_USER, ["read", "memory"]),
        (MEMORY_PROMPT_MODE_OFF, ["read"]),
    ],
)
def test_tool_definitions_follow_the_agent_allowlist_profile_and_memory_mode(
    workspace: Path, tmp_path: Path, mode: MemoryPromptMode, names: list[str]
) -> None:
    tools = StubTools()
    manager = _manager(tmp_path, tools=tools)
    agent = _agent(workspace, allowed_tools=["read"], memory_prompt_mode=mode)

    definitions = manager.provider_tool_definitions(agent)
    manager.build_system_prompt(agent)

    assert [definition["name"] for definition in definitions] == names
    assert definitions[0] == {
        "name": "read",
        "description": "Read a workspace file",
        "parameters": {"type": "object"},
    }
    assert tools.provider_allowlist_calls == [names]
    # Prompt and Provider surfaces both use the Agent's configuration profile.
    assert tools.provider_profile_agent_ids == ["coder"]
    assert tools.prompt_profile_agent_ids
    assert set(tools.prompt_profile_agent_ids) == {"coder"}


def test_shell_env_block_renders_only_for_permanent_agent_grants(
    workspace: Path,
    tmp_path: Path,
) -> None:
    tools = ToolRegistry()
    prompt_blocks = ToolPromptBlockRegistry()
    register_shell_tool(tools, CommandManager(), prompt_blocks=prompt_blocks)
    manager = _manager(
        tmp_path,
        tools=tools,
        block_definitions=prompt_blocks.block_definitions(),
    )
    granted = _agent(
        workspace,
        allowed_tools=["bash"],
        tools={"bash": {"allowed_env": ["OPENAI_API_KEY", "OPENROUTER_API_KEY"]}},
    )
    ungranted = _agent(workspace, allowed_tools=["bash"])
    bash_denied = _agent(
        workspace,
        allowed_tools=[],
        tools={"bash": {"allowed_env": ["OPENAI_API_KEY"]}},
    )

    prompt = manager.build_system_prompt(granted)
    ungranted_prompt = manager.build_system_prompt(ungranted)
    denied_prompt = manager.build_system_prompt(bash_denied)

    assert "OPENAI_API_KEY" in prompt
    assert "OPENROUTER_API_KEY" in prompt
    assert "OPENAI_API_KEY" not in ungranted_prompt
    assert "OPENROUTER_API_KEY" not in ungranted_prompt
    assert "OPENAI_API_KEY" not in denied_prompt


@pytest.mark.parametrize(
    ("mode", "project", "workspace_enabled", "scopes"),
    [
        ("off", False, True, ()),
        ("off", True, True, ("project",)),
        ("agent", False, True, ("agent",)),
        ("agent", True, True, ("agent", "project")),
        ("agent_user", False, True, ("user", "agent")),
        ("agent_user", True, True, ("user", "agent", "project")),
        ("agent_user", True, False, ("project",)),
    ],
)
def test_memory_definition_follows_configured_scopes(
    tmp_path: Path,
    workspace: Path,
    mode: MemoryPromptMode,
    project: bool,
    workspace_enabled: bool,
    scopes: tuple[str, ...],
) -> None:
    registry = ToolRegistry()
    register_memory_tool(registry, MemoryService())
    manager = _manager(tmp_path, tools=registry, block_store=_TOOLS_LIST_ON)
    full = _agent(workspace, project_memory_enabled=True)
    [canonical] = manager.provider_tool_definitions(full)
    agent = _agent(
        workspace if workspace_enabled else "",
        memory_prompt_mode=mode,
        project_memory_enabled=project,
    )
    definitions = manager.provider_tool_definitions(agent)
    assert manager.provider_tool_definitions(replace(agent, root_project_id="test")) == definitions
    if not scopes:
        assert definitions == []
        return
    [definition] = definitions
    parameters = definition["parameters"]["properties"]
    assert tuple(parameters["scope"]["enum"]) == scopes
    assert ("project_id" in parameters) == project
    for scope in ("user", "agent", "project"):
        assert (f"Scope {scope} " in definition["description"]) == (scope in scopes)
    assert definition["description"] in manager.build_system_prompt(agent)
    assert manager.provider_tool_definitions(full) == [canonical]


def test_provider_tool_definitions_derive_session_read_from_session_search(
    workspace: Path,
    tmp_path: Path,
) -> None:
    registry = ToolRegistry()
    for name in ("session_search", "session_read"):
        registry.register(
            name=name,
            description=f"{name} description",
            parameters={"type": "object", "additionalProperties": False},
            handler=lambda _context, _arguments: tool_success({}),
            activation="follows" if name == "session_read" else "configurable",
            activation_source="session_search" if name == "session_read" else None,
        )
    manager = _manager(tmp_path, tools=registry)
    agent = _agent(
        workspace,
        allowed_tools=["session_search"],
        memory_prompt_mode=MEMORY_PROMPT_MODE_OFF,
    )

    definitions = manager.provider_tool_definitions(agent)

    assert [definition["name"] for definition in definitions] == [
        "session_read",
        "session_search",
    ]


@pytest.mark.parametrize(
    ("allowed_agents", "binding", "targets"),
    [
        ([], None, ["orchestrator"]),
        (["worker", "builder@vbot"], None, ["orchestrator", "worker", "builder@vbot"]),
        (["worker", "builder@vbot"], "original", ["orchestrator", "worker", "builder@vbot"]),
        (["worker", "builder@vbot"], "replaced", ["orchestrator", "builder@vbot"]),
    ],
    ids=["self-only", "explicit-targets", "bound-target", "replaced-target"],
)
def test_provider_subagent_definition_narrows_agent_id_to_self_and_allowed_targets(
    workspace: Path,
    tmp_path: Path,
    allowed_agents: list[str],
    binding: str | None,
    targets: list[str],
) -> None:
    registry = ToolRegistry()
    registry.register(
        name="subagent",
        description="Start a Sub-Agent",
        parameters={
            "type": "object",
            "properties": {"agent_id": {"type": "string"}},
            "additionalProperties": False,
        },
        handler=lambda _context, _arguments: tool_success({}),
    )
    worker = replace(_agent(workspace, agent_id="worker"), created_at="original")
    manager = _manager(tmp_path, tools=registry, agents=[worker])
    agent = _agent(
        workspace,
        agent_id="orchestrator",
        allowed_tools=["*"],
        tools={"subagent": {"allowed_agents": allowed_agents}},
    )
    agent = replace(agent, delegation_bindings={} if binding is None else {"worker": binding})

    [definition] = manager.provider_tool_definitions(agent)

    assert definition["parameters"]["properties"]["agent_id"]["enum"] == targets
    assert "required" not in definition["parameters"]


@pytest.mark.parametrize(
    ("identity", "builtin", "allowed_tools", "offered", "maintenance_included"),
    [
        # The loader never waits for the Agent to have a Skill: one can be authored or
        # activated mid-Session.
        (True, None, ["*"], {"skill", "skill_manage"}, True),
        (True, None, ["read", "memory"], set(), False),
        # A config Agent has no private Skill home, even under a wildcard allow-list.
        (False, None, ["*"], {"skill"}, False),
        # The built-in Librarian carries skill_manage, but its own brief replaces
        # core:skill_maintenance (which teaches global edits and publish).
        (True, "librarian", ["skill", "skill_manage"], {"skill", "skill_manage"}, False),
    ],
    ids=[
        "identity-wildcard",
        "identity-disallowed",
        "config-wildcard",
        "librarian-omits-maintenance",
    ],
)
@pytest.mark.parametrize("has_skills", [False, True], ids=["empty-catalog", "filled-catalog"])
def test_skill_tools_follow_the_allowlist_and_authoring_needs_an_identity_agent(
    workspace: Path,
    tmp_path: Path,
    identity: bool,
    builtin: Literal["librarian"] | None,
    allowed_tools: list[str],
    offered: set[str],
    maintenance_included: bool,
    has_skills: bool,
) -> None:
    skills = StubSkills([StubSkill("example", "Example task")] if has_skills else [])
    manager = _manager(tmp_path, skills=skills)
    agent = _agent(workspace if identity else "", allowed_tools=allowed_tools, allowed_skills=["*"])
    if builtin is not None:
        agent = replace(agent, builtin=builtin)
    details: list[dict[str, Any]] = []

    names = {definition["name"] for definition in manager.provider_tool_definitions(agent)}
    prompt = manager.build_system_prompt(agent, block_details=details)

    assert names & {"skill", "skill_manage"} == offered
    # Loader guidance follows Tool availability, including when the catalog is empty.
    loader = next(block for block in details if block["id"] == "core:skills")
    assert loader["included"] is ("skill" in offered)
    assert ("<available_skills>" in prompt) is ("skill" in offered)
    # The skill maintenance block is owned by tool:skill_manage, except for the Librarian.
    maintenance = next(
        (block for block in details if block["id"] == "core:skill_maintenance"), None
    )
    assert bool(maintenance and maintenance["included"]) is maintenance_included


@pytest.mark.parametrize("failure", [RuntimeError, SystemExit])
def test_extension_blocks_render_only_for_loaded_extensions_and_isolate_failures(
    workspace: Path, tmp_path: Path, failure: type[BaseException]
) -> None:
    def boom(context: Any) -> str:
        raise failure("render failed")

    blocks = [
        BlockDefinition(
            id="extension:greeter",
            owner="extension:greeter",
            default_text="Hello from the greeter extension.",
        ),
        BlockDefinition(
            id="extension:good", owner="extension:good", render=lambda ctx: "Dynamic OK"
        ),
        BlockDefinition(id="extension:bad", owner="extension:bad", render=boom),
    ]
    agent = _agent(workspace)

    def prompt(loaded: list[str]) -> str:
        manager = _manager(tmp_path, block_definitions=blocks, loaded_extensions=loaded)
        return manager.build_system_prompt(agent)

    loaded = prompt(["greeter", "good", "bad"])

    assert "Hello from the greeter extension." in loaded
    # The raising dynamic block drops only itself.
    assert "Dynamic OK" in loaded
    assert "Hello from the greeter extension." not in prompt(["good", "bad"])


def test_builtin_blocks_render_only_for_that_built_in_agent(
    workspace: Path, tmp_path: Path
) -> None:
    blocks = [
        BlockDefinition(
            id="extension:live", owner="builtin:live_backend", default_text="Live call guidance."
        )
    ]
    manager = _manager(tmp_path, block_definitions=blocks)
    backend = replace(_agent(workspace, agent_id="live-backend"), builtin="live_backend")
    voice = replace(_agent(workspace, agent_id="live-voice"), builtin="live_voice")

    assert "Live call guidance." in manager.build_system_prompt(backend)
    assert "Live call guidance." not in manager.build_system_prompt(voice)
    assert "Live call guidance." not in manager.build_system_prompt(_agent(workspace))


def test_tool_block_gated_on_tool_allowlist(workspace: Path, tmp_path: Path) -> None:
    # A tool-owned block (id/owner tool:<name>) renders only when the tool is on the
    # agent's effective allowlist (gate 2 reuses the prompt tool list); a trailing *
    # matches any listed Tool with that name prefix.
    blocks = [
        BlockDefinition(
            id="tool:read",
            owner="tool:read",
            default_text="Read-file guidance.",
        ),
        BlockDefinition(
            id="extension:read_family",
            owner="tool:rea*",
            default_text="Read-family guidance.",
        ),
    ]
    manager = _manager(tmp_path, block_definitions=blocks)
    allowed = _agent(workspace, allowed_tools=["read"])
    denied = _agent(workspace, allowed_tools=["shell"])

    allowed_prompt = manager.build_system_prompt(allowed)
    denied_prompt = manager.build_system_prompt(denied)
    assert "Read-file guidance." in allowed_prompt
    assert "Read-family guidance." in allowed_prompt
    assert "Read-file guidance." not in denied_prompt
    assert "Read-family guidance." not in denied_prompt
    # With the request's Tool list given, gate 2 reads only that list.
    pinned = manager.build_system_prompt(
        denied, effective_tool_definitions=[{"name": "read_notes"}]
    )
    assert "Read-family guidance." in pinned
    assert "Read-file guidance." not in pinned


def test_subagent_block_renders_only_with_tool_and_lists_additional_targets(
    workspace: Path, tmp_path: Path
) -> None:
    class Coordinator:
        async def spawn(self, _context: Any, _arguments: Any) -> Any:
            return tool_success({})

        async def message_parent(self, _context: Any, _arguments: Any) -> Any:
            return tool_success({})

        def prompt_targets(self, _agent: Any, project_id: str | None) -> Any:
            assert project_id == "vbot"
            return [
                SubAgentPromptTarget(
                    agent_id="reviewer",
                    name="Reviewer",
                    description="Reviews completed work.",
                ),
                SubAgentPromptTarget(
                    agent_id="planner",
                    name="Planner",
                    description="Plans the work. " + "word " * 60 + "TAIL",
                ),
            ]

    tools = ToolRegistry()
    prompt_blocks = ToolPromptBlockRegistry()
    register_subagent_tools(tools, cast(Any, Coordinator()), prompt_blocks)
    manager = _manager(
        tmp_path,
        tools=tools,
        block_definitions=prompt_blocks.block_definitions(),
    )
    allowed = _agent(workspace, allowed_tools=["subagent"])
    denied = _agent(workspace, allowed_tools=[])

    prompt = manager.build_system_prompt(allowed, agent_project_id="vbot")
    denied_prompt = manager.build_system_prompt(denied, agent_project_id="vbot")
    for value in ("reviewer", "Reviewer", "Reviews completed work.", TARGET_CHOICE_RULE):
        assert value in prompt
        assert value not in denied_prompt
    # A long repository description keeps its start, cut at a word.
    [planner_line] = [line for line in prompt.splitlines() if "`planner`" in line]
    assert "Plans the work." in planner_line and planner_line.endswith("word...")
    assert "TAIL" not in prompt
    assert len(planner_line.split(" — ")[-1]) <= TARGET_DESCRIPTION_MAX_CHARACTERS + 3


def test_subagent_block_stays_visible_without_additional_targets(
    workspace: Path, tmp_path: Path
) -> None:
    coordinator = SimpleNamespace(
        spawn=lambda _context, _arguments: tool_success({}),
        message_parent=lambda _context, _arguments: tool_success({}),
        prompt_targets=lambda _agent, _project_id: [],
    )
    tools = ToolRegistry()
    prompt_blocks = ToolPromptBlockRegistry()
    register_subagent_tools(tools, cast(Any, coordinator), prompt_blocks)
    manager = _manager(
        tmp_path,
        tools=tools,
        block_definitions=prompt_blocks.block_definitions(),
    )
    agent = _agent(
        workspace,
        allowed_tools=["subagent"],
        tools={"subagent": {"allowed_agents": []}},
    )

    prompt = manager.build_system_prompt(agent)
    denied = manager.build_system_prompt(_agent(workspace, allowed_tools=[]))

    assert prompt != denied
    assert TARGET_CHOICE_RULE not in prompt


def test_project_choices_belong_to_the_tool_not_the_system_prompt(
    workspace: Path, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    projects = ProjectStore(tmp_path / "data")
    projects.create("vbot", "vBot", repo)
    tools = ToolRegistry()
    prompt_blocks = ToolPromptBlockRegistry()
    register_project_tool(
        tools,
        projects,
        lambda: cast(Any, None),
        lambda *_: [],
        FileReadState(),
    )
    manager = _manager(
        tmp_path,
        tools=tools,
        block_definitions=prompt_blocks.block_definitions(),
    )
    identity = replace(
        _agent(workspace, allowed_tools=["project"]),
        root_project_id="vbot",
    )
    denied = _agent(workspace, allowed_tools=[])
    config_agent = _agent("", allowed_tools=["*"], memory_prompt_mode=MEMORY_PROMPT_MODE_OFF)

    prompt = manager.build_system_prompt(identity)

    definition = next(
        t for t in manager.provider_tool_definitions(identity) if t["name"] == "project"
    )
    parameter = definition["parameters"]["properties"]["project_id"]
    assert "- vbot: vBot" in parameter["description"]
    assert model_path(repo.resolve()) not in str(definition)
    assert "enum" not in parameter
    assert "- vbot: vBot" not in prompt
    assert "Registered Projects:" not in prompt
    assert "tool:project" not in {block.id for block in prompt_blocks.block_definitions()}
    assert manager.provider_tool_definitions(
        replace(identity, root_project_id=None)
    ) == manager.provider_tool_definitions(identity)
    assert not any(t["name"] == "project" for t in manager.provider_tool_definitions(denied))
    assert not any(t["name"] == "project" for t in manager.provider_tool_definitions(config_agent))

    projects.update("vbot", cwd=tmp_path / "moved")
    unchanged = next(
        t for t in manager.provider_tool_definitions(identity) if t["name"] == "project"
    )
    assert unchanged == definition
    projects.update("vbot", display_name="Renamed Project")
    changed = next(t for t in manager.provider_tool_definitions(identity) if t["name"] == "project")
    assert (
        "- vbot: Renamed Project"
        in changed["parameters"]["properties"]["project_id"]["description"]
    )
    assert model_path(tmp_path / "moved") not in str(changed)


def test_enabled_tools_list_block_names_tools_as_the_model_sees_them(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # core:tools_list ships disabled; a saved layout that switches it on renders the
    # name/description list, an opt-in booster for models that attend poorly to
    # native Tool schemas.
    monkeypatch.setattr(model_names, "_MODEL_NAMES", {"read": "host_read"})
    agent = _agent(workspace, allowed_tools=["read"])

    prompt = _manager(tmp_path, block_store=_TOOLS_LIST_ON).build_system_prompt(agent)

    assert "- host_read: Read a workspace file" in prompt


def test_session_grant_drives_provider_and_enabled_live_tool_list(
    workspace: Path, tmp_path: Path
) -> None:
    registry = ToolRegistry()
    registry.register(
        name="session_board",
        description="Post to the Session board.",
        parameters={"type": "object", "additionalProperties": False},
        handler=lambda _context, _arguments: tool_success({}),
        session_scoped=True,
        activation="session_grant",
    )
    manager = _manager(tmp_path, tools=registry, block_store=_TOOLS_LIST_ON)
    agent = _agent(workspace, allowed_tools=[])

    preview_definitions = manager.provider_tool_definitions(agent)
    preview_prompt = manager.build_system_prompt(agent)
    live_definitions = manager.provider_tool_definitions(
        agent,
        session_tool_grants=("session_board",),
    )
    live_prompt = manager.build_system_prompt(
        agent,
        effective_tool_definitions=live_definitions,
        session_tool_grants=("session_board",),
    )

    assert preview_definitions == []
    assert "session_board" not in preview_prompt
    assert [definition["name"] for definition in live_definitions] == ["session_board"]
    assert "- session_board: Post to the Session board." in live_prompt


def test_on_demand_tools_are_listed_in_their_block_instead_of_the_tool_list(
    workspace: Path, tmp_path: Path
) -> None:
    registry = ToolRegistry()
    prompt_blocks = ToolPromptBlockRegistry()
    register_call_tool(registry)
    register_load_tools_tool(registry, prompt_blocks)
    for name, description in (
        ("read", "Read a file."),
        ("zip", "Pack files. Keeps modes."),
        ("fetch", "Fetch a page."),
    ):
        registry.register(
            name, description, {"type": "object"}, lambda _context, _args: tool_success({})
        )
    zip_guidance = BlockDefinition(id="tool:zip", owner="tool:zip", default_text="Zip guidance.")
    manager = _manager(
        tmp_path,
        tools=registry,
        block_store=_TOOLS_LIST_ON,
        block_definitions=[*prompt_blocks.block_definitions(), zip_guidance],
    )
    agent = replace(
        _agent(workspace, allowed_tools=["read", "zip", "fetch"]),
        tool_loading={"on_demand": True, "always_loaded": ["read"]},
    )

    definitions = manager.provider_tool_definitions(agent)
    live = manager.build_system_prompt(agent)

    # On-demand includes both transports in the definitions used to build the pin.
    assert sorted(str(definition["name"]) for definition in definitions) == [
        "call_tool",
        "fetch",
        "load_tools",
        "read",
        "zip",
    ]
    assert "## Tools Loaded on Demand\n\n" in live
    assert (
        "\n\n- fetch: Fetch a page.\n- zip: Pack files."
        in live.split("## Tools Loaded on Demand")[1]
    )
    # The Tool list block shows only what the Tool list keeps; Tool blocks still render.
    assert "- read: Read a file." in live
    assert "Keeps modes" not in live
    assert "Zip guidance." in live

    # A pinned epoch lists its pinned entries; with none left the block renders nothing.
    kept = [
        definition
        for definition in definitions
        if definition["name"] in ("read", "call_tool", "load_tools")
    ]
    pinned = manager.build_system_prompt(
        agent, effective_tool_definitions=kept, on_demand_tools=(("zip", "Pack files."),)
    )
    assert "\n- zip: Pack files." in pinned
    assert "fetch" not in pinned
    assert "Zip guidance." in pinned
    empty = manager.build_system_prompt(agent, effective_tool_definitions=kept, on_demand_tools=())
    assert "## Tools Loaded on Demand" not in empty

    switched_off = manager.build_system_prompt(replace(agent, tool_loading={"on_demand": False}))
    assert "## Tools Loaded on Demand" not in switched_off
    assert "load_tools" not in switched_off
    assert "- zip: Pack files. Keeps modes." in switched_off

    # Only the list disappears when there is nothing to load.
    keeps_all = replace(
        agent, tool_loading={"on_demand": True, "always_loaded": ["read", "zip", "fetch"]}
    )
    no_tools = replace(agent, tool_access=ToolAccess(mode="none"))
    assert sorted(
        str(definition["name"]) for definition in manager.provider_tool_definitions(keeps_all)
    ) == ["call_tool", "fetch", "load_tools", "read", "zip"]
    assert "## Tools Loaded on Demand" not in manager.build_system_prompt(keeps_all)
    assert manager.provider_tool_definitions(no_tools) == []
    assert "load_tools" not in manager.build_system_prompt(no_tools)


@pytest.mark.parametrize(
    "tool_loading",
    [{"on_demand": False}, {"on_demand": True, "always_loaded": ["read", "design", "editor"]}],
    ids=["ordinary-tools-listed", "apps-in-always-loaded"],
)
def test_only_offered_apps_are_listed_for_discovery_regardless_of_tool_loading(
    workspace: Path, tmp_path: Path, tool_loading: dict[str, Any]
) -> None:
    registry = ToolRegistry()
    blocks = ToolPromptBlockRegistry()
    register_call_tool(registry)
    register_load_tools_tool(registry, blocks)
    registry.register("read", "Read a file.", {"type": "object"}, lambda *_: {})

    async def refresh(_context: Any) -> None:
        raise AssertionError("Rendering the prompt must not run app discovery")

    for name, summary in (("design", "Draw diagrams."), ("editor", None), ("blocked", "Hidden.")):
        registry.register(
            name,
            "Management only.",
            {"type": "object"},
            lambda *_: {},
            summary=summary,
            catalog_refresh=refresh,
        )
    manager = _manager(
        tmp_path,
        tools=registry,
        block_store=_TOOLS_LIST_ON,
        block_definitions=blocks.block_definitions(),
    )
    agent = replace(
        _agent(workspace, allowed_tools=["read", "design", "editor"]),
        tool_loading=tool_loading,
    )
    definitions = manager.provider_tool_definitions(agent)
    listed = [d for d in definitions if d["name"] not in {"design", "editor"}]
    assert {d["name"] for d in listed} == {"load_tools", "call_tool", "read"}
    live = manager.build_system_prompt(agent)
    assert "- App: design — Draw diagrams." in live.splitlines()
    assert "- App: editor" in live.splitlines()
    assert "Management only." not in live
    assert "blocked" not in live
    assert "- read: Read a file." in live

    # A prompt epoch keeps its app labels even when the registry would disagree.
    pinned = manager.build_system_prompt(
        agent,
        effective_tool_definitions=listed,
        on_demand_tools=(("previous", "Old app."),),
        tool_groups={"previous"},
    )
    assert "- App: previous — Old app." in pinned.splitlines()
    assert "- App: design" not in pinned


def test_fixed_tool_set_only_gets_app_transports_for_selected_apps(
    workspace: Path, tmp_path: Path
) -> None:
    registry = ToolRegistry()
    register_call_tool(registry)
    register_load_tools_tool(registry)

    async def refresh(_context: Any) -> None:
        raise AssertionError("A definition read must not run app discovery")

    registry.register(
        "app", "Management only.", {"type": "object"}, lambda *_: {}, catalog_refresh=refresh
    )
    registry.register("read", "Read a file.", {"type": "object"}, lambda *_: {})
    manager = _manager(tmp_path, tools=registry)
    agent = _agent(workspace, allowed_tools=["app", "read"])
    for selected in ((), ("app",)):
        access = ToolAccess(mode="selected", allowed=("read", *selected), fixed=True, exact=True)
        definitions = manager.provider_tool_definitions(replace(agent, tool_access=access))
        assert {d["name"] for d in definitions} == (
            {"read", "app", "load_tools", "call_tool"} if selected else {"read"}
        )


@pytest.mark.parametrize(
    ("caller", "expected"),
    [
        ("owner", ["owner", "private", "sibling"]),
        ("private", ["private", "sibling"]),
        ("outsider", ["outsider"]),
    ],
)
def test_provider_subagent_enum_contains_only_permitted_private_targets(
    workspace, tmp_path, caller, expected
):
    from core.agents import AgentPlacement

    registry = ToolRegistry()
    registry.register(
        name="subagent",
        description="Start",
        parameters={
            "type": "object",
            "properties": {"agent_id": {"type": "string"}},
            "additionalProperties": False,
        },
        handler=lambda _context, _arguments: tool_success({}),
    )
    owner = replace(
        _agent(workspace, agent_id="owner"),
        created_at="owner-proof",
        tools={"subagent": {"allowed_agents": []}},
    )
    private = replace(
        _agent(workspace, agent_id="private"),
        placement=AgentPlacement("private", "owner", "owner-proof"),
        tools={"subagent": {"allowed_agents": ["owner"]}},
    )
    sibling = replace(private, id="sibling")
    outsider = replace(
        _agent(workspace, agent_id="outsider"), tools={"subagent": {"allowed_agents": ["private"]}}
    )
    agents = [owner, private, sibling, outsider]
    manager = _manager(tmp_path, tools=registry, agents=agents)
    [definition] = manager.provider_tool_definitions(
        next(agent for agent in agents if agent.id == caller)
    )
    assert definition["parameters"]["properties"]["agent_id"]["enum"] == expected
