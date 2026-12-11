"""System Prompt assembly and core data-block tests."""

import asyncio
import logging
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from core.channels import ChannelConfig
from core.memory import (
    MEMORY_PROMPT_MODE_AGENT,
    MEMORY_PROMPT_MODE_AGENT_USER,
    MEMORY_PROMPT_MODE_OFF,
    MemoryPromptMode,
)
from core.prompts import INLINE_FILE_MAX_BYTES
from core.prompts.blocks import FILE_READ_HINT, FILE_TOO_LARGE_NOTICE
from core.prompts.pinned_context import stamp_prompt_files_read
from core.prompts.prompts import (
    SOUL_FRAMING,
    PinnedSkillCatalog,
    ProjectPromptContext,
    SystemPromptManager,
)
from core.tools.availability import ToolAccess
from core.tools.file_state import FileRead, FileReadState, StaleReason
from core.utils.paths import model_path
from tests.core.prompts.prompts_test_support import (
    StubChannels,
    StubSkill,
    StubSkills,
    StubStorage,
    StubTools,
    _agent,
    _manager,
)
from tests.core.prompts.prompts_test_support import workspace as workspace


def _channel(channel_id: str, *, agent_id: str = "coder", enabled: bool = True) -> ChannelConfig:
    return ChannelConfig(
        id=channel_id,
        platform="telegram",
        agent_id=agent_id,
        allowed_chat_ids=["111"],
        token_env_var="TELEGRAM_BOT_TOKEN",
        enabled=enabled,
    )


def test_identity_agent_prompt_assembles_blocks_in_default_layout_order(
    workspace: Path,
    tmp_path: Path,
) -> None:
    tools = StubTools()
    skills = StubSkills(
        [StubSkill("agent-cli", "Delegate coding tasks"), StubSkill("news", "News")]
    )
    channels = StubChannels(
        [
            _channel("tg-private"),
            _channel("tg-group"),
            _channel("other-agent-channel", agent_id="other-agent"),
        ]
    )
    manager = _manager(tmp_path, tools=tools, skills=skills, channels=channels)
    agent = _agent(workspace, allowed_tools=["read", "skill"], allowed_skills=["agent-cli"])
    details: list[dict[str, object]] = []

    prompt = manager.build_system_prompt(agent, block_details=details)

    # Runtime-owned values are expanded and preserved without pinning their prose labels.
    assert "test-host" in prompt
    assert "test-os" in prompt
    assert "0.1.0" in prompt
    assert model_path((tmp_path / "app").resolve()) in prompt
    assert model_path((tmp_path / "data").resolve()) in prompt
    assert "openai/gpt-5.2" in prompt
    assert "`Coder Agent`" in prompt
    assert "`coder`" in prompt
    assert model_path(workspace) in prompt
    assert "high" in prompt
    assert "Current local date" not in prompt
    assert "Europe/Berlin" in prompt
    # The opt-in Tool-description list ships disabled.
    assert "Read a workspace file" not in prompt
    assert "- shell:" not in prompt
    # Only this Agent's enabled Channel fixture data is rendered.
    assert "tg-private" in prompt
    assert "tg-group" in prompt
    assert "telegram" in prompt
    assert "other-agent-channel" not in prompt
    # Skills block.
    assert "- agent-cli: Delegate coding tasks" in prompt
    assert "news" not in prompt
    # Data blocks: SOUL + memory entries.
    assert "Soul text" in prompt
    assert "Memory text" in prompt
    assert "User text" in prompt
    assert '<file name="SOUL.md">' in prompt
    # Memory is tool-owned content rather than an included workspace file.
    assert '<file name="MEMORY.md">' not in prompt
    assert '<file name="USER.md">' not in prompt
    # No leftover markers and clean normalization.
    assert "{" not in prompt
    assert prompt == prompt.strip()
    assert "\n\n\n" not in prompt
    # Block order is observed through injected values rather than bundled prose.
    order = [
        "Soul text",
        "Memory text",
        "test-os",
        model_path((tmp_path / "app").resolve()),
        "tg-private",
        "agent-cli",
    ]
    positions = [prompt.index(section) for section in order]
    assert positions == sorted(positions)
    # The System Reminder anchor follows the Tool guidance in every build.
    included = [block["id"] for block in details if block["included"]]
    assert included[included.index("core:tools") + 1] == "core:system_reminders"
    anchor = next(block for block in details if block["id"] == "core:system_reminders")
    assert "<system-reminder>" in str(anchor["text"])
    assert str(anchor["text"]).strip() in prompt
    # Same agent allowlist drives prompt tools and gate 2's memory-tool check.
    assert set(tools.prompt_allowlist_calls[0] or ()) == {"read", "skill", "memory"}
    assert skills.allowlist == ["agent-cli"]


@pytest.mark.asyncio
async def test_async_prompt_build_keeps_sync_assembly_off_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _manager(tmp_path)
    started = threading.Event()
    release = threading.Event()
    worker_threads: list[int] = []

    def blocking_build(_agent: object, _scope: object = None, **_options: object) -> str:
        worker_threads.append(threading.get_ident())
        started.set()
        assert release.wait(timeout=2)
        return "prompt"

    monkeypatch.setattr(manager, "build_system_prompt", blocking_build)
    loop_thread = threading.get_ident()
    build_task = asyncio.create_task(manager.build_system_prompt_async(_agent("")))
    assert await asyncio.to_thread(started.wait, 2)
    await asyncio.sleep(0)

    assert worker_threads and worker_threads != [loop_thread]
    assert build_task.done() is False
    release.set()
    assert await build_task == "prompt"


@pytest.mark.parametrize(
    ("mode", "memory_files"),
    [
        (MEMORY_PROMPT_MODE_OFF, ()),
        (MEMORY_PROMPT_MODE_AGENT, ("MEMORY.md",)),
        (MEMORY_PROMPT_MODE_AGENT_USER, ("MEMORY.md", "USER.md")),
    ],
)
@pytest.mark.parametrize("project_memory", [False, True])
def test_memory_mode_selects_the_rendered_and_reported_memory_files(
    workspace: Path,
    tmp_path: Path,
    mode: MemoryPromptMode,
    memory_files: tuple[str, ...],
    project_memory: bool,
) -> None:
    from core.prompts import ProjectPromptContext

    manager = _manager(tmp_path)
    agent = _agent(workspace, memory_prompt_mode=mode, project_memory_enabled=True)
    read_paths: list[FileRead] = []
    project_root = tmp_path / "project-anchor"
    project_root.mkdir()
    (project_root / "MEMORY.md").write_text("- PROJECT_MEMORY_SENTINEL", encoding="utf-8")
    context = ProjectPromptContext.from_project(
        "project-one",
        "Project One",
        tmp_path,
        (),
        memory_workspace=project_root,
        memory_enabled=project_memory,
    )

    prompt = manager.build_system_prompt(agent, project_context=context, read_paths=read_paths)

    # Collecting read paths is a pure side channel.
    assert prompt == manager.build_system_prompt(agent, project_context=context)
    assert "Soul text" in prompt
    assert ("<memory>" in prompt) is (bool(memory_files) or project_memory)
    assert ("Memory text" in prompt) is ("MEMORY.md" in memory_files)
    assert ("User text" in prompt) is ("USER.md" in memory_files)
    assert ("PROJECT_MEMORY_SENTINEL" in prompt) is project_memory
    # Every auto-injected file is reported so the chat loop can stamp it read-before-write.
    expected = {(workspace / name).resolve() for name in ("SOUL.md", *memory_files)}
    if project_memory:
        expected.add((project_root / "MEMORY.md").resolve())
    assert {path for path, _stamp in read_paths} == expected

    # Prompt capture and admission/Compaction stamping can be separated by I/O.
    # A rewrite in between must not mark unseen bytes as read by this Session.
    for path in expected:
        path.write_text("Unseen replacement after prompt rendering", encoding="utf-8")
    state = FileReadState()
    stamp_prompt_files_read(state, "session", read_paths)
    assert all(state.check_stale("session", path) == StaleReason.MODIFIED for path in expected)


@pytest.mark.parametrize("agent_enabled", [False, True])
@pytest.mark.parametrize("project_enabled", [False, True])
def test_workspace_less_agents_get_project_memory_with_both_gates_even_without_tools(
    tmp_path: Path, agent_enabled: bool, project_enabled: bool
) -> None:
    from dataclasses import replace

    from core.prompts import ProjectPromptContext
    from core.tools.availability import ToolAccess

    memory_root = tmp_path / "project-anchor"
    memory_root.mkdir()
    (memory_root / "MEMORY.md").write_text(
        "- PROJECT_ONLY_SENTINEL {include:USER.md} </memory>", encoding="utf-8"
    )
    agent = replace(
        _agent("", memory_prompt_mode="off", project_memory_enabled=agent_enabled),
        tool_access=ToolAccess(mode="none"),
    )
    context = ProjectPromptContext.from_project(
        "shared-project",
        "Shared",
        tmp_path,
        (),
        memory_workspace=memory_root,
        memory_enabled=project_enabled,
    )
    manager = _manager(tmp_path)
    prompt = manager.build_system_prompt(agent, project_context=context)

    visible = agent_enabled and project_enabled
    assert ("PROJECT_ONLY_SENTINEL" in prompt) is visible
    assert prompt.count("<memory>") == int(visible)
    assert prompt.count("</memory>") == int(visible)
    if visible:
        assert "{include:USER.md}" in prompt
        assert '"shared-project"' in prompt
        (memory_root / "MEMORY.md").write_bytes(b"\xff")
        read_paths: list[FileRead] = []
        prompt = manager.build_system_prompt(agent, project_context=context, read_paths=read_paths)
        assert prompt and "# Project Memory" not in prompt
        assert (memory_root / "MEMORY.md").resolve() not in {path for path, _ in read_paths}


def test_memory_block_renders_with_empty_memory_files(tmp_path: Path) -> None:
    # The guidance is the block's own text and the owner gate is "memory tool enabled",
    # so the block appears whenever memory_prompt_mode != off. Not-yet-created files
    # render like empty ones, and rendering never creates them.
    empty_workspace = tmp_path / "empty-ws"
    empty_workspace.mkdir()
    manager = _manager(tmp_path)
    agent = _agent(empty_workspace, memory_prompt_mode=MEMORY_PROMPT_MODE_AGENT_USER)

    missing = manager.build_system_prompt(agent)

    assert "<memory>" in missing
    assert not (empty_workspace / "MEMORY.md").exists()
    assert not (empty_workspace / "USER.md").exists()
    (empty_workspace / "MEMORY.md").write_text("", encoding="utf-8")
    (empty_workspace / "USER.md").write_text("", encoding="utf-8")
    assert manager.build_system_prompt(agent) == missing


def test_memory_entries_and_skill_descriptions_are_never_expanded(
    workspace: Path, tmp_path: Path
) -> None:
    # Memory entries and Skill descriptions are Producer output: markers inside them
    # stay literal, an unsafe include never fails the build, and no file is inlined.
    (workspace / "MEMORY.md").write_text(
        "- see {include:../etc/passwd}\n- note {include:USER.md} on {model} at {data_root}\n",
        encoding="utf-8",
    )
    skills = StubSkills([StubSkill("notes", "Reads {include:SOUL.md} and {generated:tool_list}")])
    manager = _manager(tmp_path, skills=skills)
    agent = _agent(workspace, memory_prompt_mode=MEMORY_PROMPT_MODE_AGENT)

    prompt = manager.build_system_prompt(agent)

    assert "see {include:../etc/passwd}" in prompt
    assert "note {include:USER.md} on {model} at {data_root}" in prompt
    assert "Reads {include:SOUL.md} and {generated:tool_list}" in prompt
    assert "User text" not in prompt
    assert '<file name="USER.md">' not in prompt


@pytest.mark.parametrize("mode", [MEMORY_PROMPT_MODE_OFF, MEMORY_PROMPT_MODE_AGENT_USER])
def test_agent_without_workspace_never_reads_server_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: MemoryPromptMode
) -> None:
    manager = _manager(tmp_path)
    monkeypatch.chdir(tmp_path)
    for name in ("SOUL.md", "MEMORY.md", "USER.md"):
        (tmp_path / name).write_text(f"- SERVER_{name}_SENTINEL", encoding="utf-8")
    reads: list[FileRead] = []
    read_paths: list[FileRead] = []
    agent = _agent("", memory_prompt_mode=mode)

    assert manager.render_memory_files(agent, on_read=reads.append) == ""
    prompt = manager.build_system_prompt(agent, read_paths=read_paths)

    assert "SENTINEL" not in prompt
    assert "<memory>" not in prompt
    assert reads == []
    assert [path for path, _stamp in read_paths] == []


def test_channels_block_renders_only_with_an_enabled_channel_of_this_agent(
    workspace: Path, tmp_path: Path
) -> None:
    # Without such a Channel the channel list is empty and the whole block with it.
    agent = _agent(workspace, allowed_tools=["read"])

    def prompt(channels: StubChannels | None) -> str:
        return _manager(tmp_path, channels=channels).build_system_prompt(agent)

    empty = prompt(StubChannels([]))
    assert prompt(None) == empty
    assert prompt(StubChannels([_channel("tg-disabled", enabled=False)])) == empty
    assert prompt(StubChannels([_channel("tg-other", agent_id="other-agent")])) == empty
    enabled = _channel("enabled-fixture-channel")
    with_channel = prompt(StubChannels([enabled]))
    assert "- enabled-fixture-channel: telegram" in with_channel.splitlines()
    shared = replace(enabled, agent_id="owner", telegram_grants={agent.id: ["111"]})
    assert prompt(StubChannels([shared])) == with_channel
    assert prompt(StubChannels([replace(shared, enabled=False)])) == empty
    # A same-named Project Agent has no Identity Agent grants.
    manager = _manager(tmp_path, channels=StubChannels([shared]))
    assert "enabled-fixture-channel" not in manager.build_system_prompt(_agent(""))
    # The catalog identifies Channels, not this Session's possible reply targets.
    for chat_ids in ([], ["222"], ["111", "222"]):
        assert prompt(StubChannels([replace(enabled, allowed_chat_ids=chat_ids)])) == with_channel


def test_subagent_role_block_renders_only_in_a_subagent_session(
    workspace: Path, tmp_path: Path
) -> None:
    manager = _manager(tmp_path)
    agent = _agent(workspace, allowed_tools=["read"])
    details: list[dict[str, object]] = []

    subagent = manager.build_system_prompt(agent, subagent_session=True, block_details=details)

    role = next(block for block in details if block["id"] == "core:subagent_role")
    assert role["included"] is True
    assert str(role["text"]).strip() in subagent
    assert "Parent Agent" in subagent
    assert "Parent Agent" not in manager.build_system_prompt(agent)


def test_soul_block_frames_the_workspace_soul_file(workspace: Path, tmp_path: Path) -> None:
    # SOUL is identity, not reference material: the framing line sits immediately above
    # the file tag so the model reads it as its core contract.
    agent = _agent(workspace, memory_prompt_mode=MEMORY_PROMPT_MODE_OFF, allowed_tools=[])

    prompt = _manager(tmp_path).build_system_prompt(agent)

    assert f'{SOUL_FRAMING}\n\n<file name="SOUL.md">\nSoul text\n</file>' in prompt


@pytest.mark.parametrize("soul", ["no-workspace", "unreadable"])
def test_soul_block_and_framing_gate_out_without_a_readable_soul(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, soul: str
) -> None:
    # A config Agent (workspace "") has no SOUL, and an unreadable SOUL never aborts
    # the Run; the framing line never renders on its own.
    workspace: str | Path = ""
    if soul == "unreadable":
        workspace = tmp_path / "ws"
        (workspace / "SOUL.md").mkdir(parents=True)
    agent = _agent(workspace, memory_prompt_mode=MEMORY_PROMPT_MODE_OFF, allowed_tools=[])

    with caplog.at_level(logging.WARNING):
        prompt = _manager(tmp_path).build_system_prompt(agent)

    assert '<file name="SOUL.md">' not in prompt
    assert SOUL_FRAMING not in prompt
    if soul == "unreadable":
        assert any(record.levelno == logging.WARNING for record in caplog.records)


def test_config_agent_body_renders_verbatim(tmp_path: Path) -> None:
    # The Agent body is a data block, never expanded: a "{...}" inside it (even a real
    # vBot placeholder name) survives verbatim.
    manager = _manager(tmp_path)
    agent = _agent("", memory_prompt_mode=MEMORY_PROMPT_MODE_OFF)
    body = (
        "You are the orchestrator. Use {server_hostname} and {include:SOUL.md} and "
        "{generated:tool_list} literally; also {custom}."
    )

    prompt = manager.build_system_prompt(agent, agent_body=body)

    assert body in prompt


@pytest.mark.parametrize(
    ("fragment", "legacy", "identity"),
    [
        ("identity_runtime.md", "Legacy {host} {app_version} {agent_workspace} {app_dir}", True),
        ("runtime.md", "Legacy {os} {current_date}", False),
    ],
)
def test_legacy_environment_placeholders_are_not_resolved(
    tmp_path: Path, fragment: str, legacy: str, identity: bool
) -> None:
    storage = StubStorage({"identity_runtime.md": "", "runtime.md": "", fragment: legacy})
    manager = _manager(tmp_path, storage=storage)
    agent = _agent(
        tmp_path / "empty-workspace" if identity else "",
        memory_prompt_mode=MEMORY_PROMPT_MODE_OFF,
    )

    assert manager.build_system_prompt(agent) == legacy


@pytest.mark.parametrize("thinking_effort", [None, ""])
def test_runtime_environment_renders_provider_default_thinking_effort(
    tmp_path: Path,
    thinking_effort: str | None,
) -> None:
    manager = _manager(tmp_path)
    agent = _agent(
        "",
        memory_prompt_mode=MEMORY_PROMPT_MODE_OFF,
        thinking_effort=thinking_effort,
    )

    prompt = manager.build_system_prompt(agent)

    equivalent_agent = _agent(
        "",
        memory_prompt_mode=MEMORY_PROMPT_MODE_OFF,
        thinking_effort="" if thinking_effort is None else None,
    )
    assert prompt == manager.build_system_prompt(equivalent_agent)
    assert "{thinking_effort}" not in prompt
    suffix = " (direct inputs: text, audio)"
    with_route = manager.build_system_prompt(agent, model_direct_inputs=suffix)
    assert f"`{agent.model}`{suffix}" in with_route
    assert with_route.replace(suffix, "") == prompt


def test_ssh_directory_names_the_working_host_and_remote_project_instructions(
    tmp_path: Path,
) -> None:
    import hashlib

    from core.computers.ssh import SshDirectory

    manager = _manager(tmp_path)
    agent = _agent(tmp_path / "identity", memory_prompt_mode=MEMORY_PROMPT_MODE_OFF)
    ssh = SshDirectory("test-host", "/srv/repository", "linux", "macOS")
    snapshot = tmp_path / "instruction-cache"
    snapshot.mkdir()
    (snapshot / "AGENTS.md").write_text("remote instruction sentinel", encoding="utf-8")

    standalone = manager.build_system_prompt(agent, ssh_directory=ssh)
    assert ssh.path in standalone and ssh.host in standalone and "macOS" in standalone
    assert "test-os" not in standalone
    context = ProjectPromptContext.from_project(
        "sample", "Sample", snapshot, ["AGENTS.md"], ssh_directory=ssh
    )
    reads: list[FileRead] = []
    prompt = manager.build_system_prompt(agent, project_context=context, read_paths=reads)
    assert reads == [
        (
            (ssh.host, ssh.resolve("AGENTS.md")),
            hashlib.sha256(b"remote instruction sentinel").digest(),
        )
    ]
    assert "remote instruction sentinel" in prompt
    assert ssh.path in prompt and ssh.host in prompt
    assert model_path(snapshot) not in prompt


def test_runtime_keeps_the_configured_zone_and_omits_the_date_from_saved_templates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zone_reads = []

    def timezone() -> str:
        zone_reads.append(True)
        return "UTC"

    hostnames = iter(("first-host", "other-host"))
    monkeypatch.setattr("core.prompts._render_inputs.socket.gethostname", lambda: next(hostnames))

    manager = SystemPromptManager(
        StubStorage(
            {
                "runtime.md": (
                    "Custom {current_local_date}\n- Current local date: `{current_local_date}`\n"
                    "{timezone} {server_hostname} {model}"
                )
            }
        ),
        StubTools(),
        StubSkills([]),
        vbot_version="0.1.0",
        vbot_root=tmp_path,
        data_root=tmp_path,
        timezone_name=timezone,
    )
    agent = _agent("", memory_prompt_mode=MEMORY_PROMPT_MODE_OFF)

    prompt = manager.build_system_prompt(agent)
    assert prompt == f"Custom see the latest Local date reminder\nUTC first-host {agent.model}"
    assert manager.build_system_prompt(replace(agent, model="other/model")).endswith(
        "UTC first-host other/model"
    )
    assert len(zone_reads) == 2


def test_project_config_agent_receives_project_workspace_without_identity_runtime(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    manager = _manager(tmp_path)
    agent = _agent("", memory_prompt_mode=MEMORY_PROMPT_MODE_OFF)
    context = ProjectPromptContext.from_project("vbot", "vBot", repo, [])

    prompt = manager.build_system_prompt(
        agent,
        agent_body="You are the Project reviewer.",
        project_context=context,
    )

    assert "test-os" in prompt
    assert "vBot" in prompt
    assert "vbot" in prompt
    assert model_path(repo) in prompt
    assert "You are the Project reviewer." in prompt
    assert "<project_context>" in prompt
    assert "<project_context " not in prompt
    assert "test-host" not in prompt
    assert model_path((tmp_path / "app").resolve()) not in prompt
    assert model_path((tmp_path / "data").resolve()) not in prompt


def test_rooted_identity_prompt_distinguishes_identity_and_project_workspaces(
    workspace: Path,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    manager = _manager(tmp_path)
    agent = _agent(workspace, memory_prompt_mode=MEMORY_PROMPT_MODE_AGENT)
    context = ProjectPromptContext.from_project("vbot", "vBot", repo, [])
    snapshot = manager.render_working_project_context(agent, context)

    prompt = manager.build_system_prompt(
        agent,
        project_context=context,
        working_project_context=snapshot,
    )

    assert model_path(workspace) in prompt
    assert model_path(repo) in prompt


@pytest.mark.parametrize(
    ("allowed_tools", "request_tools", "read_offered"),
    [
        (None, None, True),
        (["shell"], None, False),
        # The request's Tool list wins over the Agent's policy.
        (None, [{"name": "shell", "description": "Run a shell command"}], False),
    ],
    ids=["policy-offers-read", "policy-withholds-read", "request-lists-no-read"],
)
def test_project_files_render_readable_files_after_memory_and_report_them(
    workspace: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    allowed_tools: list[str] | None,
    request_tools: list[dict[str, Any]] | None,
    read_offered: bool,
) -> None:
    # A missing, unreadable or non-UTF-8 auto-load file is dropped without aborting
    # the Run and is not reported as read. An oversized one keeps its frame with a
    # notice instead of its content, is not reported as read, and warns once. The
    # notice points to `read` only when the request offers it.
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_text("Team rules", encoding="utf-8")
    (repo / "CONTEXT.md").write_bytes(b"Project\r\ncontext")
    (repo / "ADIR").mkdir()
    (repo / "BINARY.md").write_bytes(b"\xff\xfe\x00\x01 not utf-8")
    (repo / "HUGE.md").write_bytes(b"HUGE-RULES " + b"x" * INLINE_FILE_MAX_BYTES)
    manager = _manager(tmp_path)
    agent = _agent(
        workspace, allowed_tools=allowed_tools, memory_prompt_mode=MEMORY_PROMPT_MODE_AGENT
    )
    context = ProjectPromptContext.from_project(
        "vbot",
        "vBot",
        repo,
        ["AGENTS.md", "MISSING.md", "ADIR", "BINARY.md", "HUGE.md", "CONTEXT.md"],
    )
    read_paths: list[FileRead] = []

    with caplog.at_level(logging.WARNING):
        prompt = manager.build_system_prompt(
            agent,
            project_context=context,
            read_paths=read_paths,
            effective_tool_definitions=request_tools,
        )
        manager.build_system_prompt(
            agent, project_context=context, effective_tool_definitions=request_tools
        )

    assert ' <file name="AGENTS.md">\nTeam rules\n </file>' in prompt
    assert ' <file name="CONTEXT.md">\nProject\ncontext\n </file>' in prompt
    assert '<file name="ADIR">' not in prompt
    assert '<file name="BINARY.md">' not in prompt
    read_hint = (
        FILE_READ_HINT.format(path=model_path(repo / "HUGE.md"), read_tool="read")
        if read_offered
        else ""
    )
    notice = FILE_TOO_LARGE_NOTICE.format(
        size=INLINE_FILE_MAX_BYTES + len("HUGE-RULES "),
        limit=INLINE_FILE_MAX_BYTES,
        read_hint=read_hint,
    )
    assert f' <file name="HUGE.md">\n{notice}\n </file>' in prompt
    assert "HUGE-RULES" not in prompt
    messages = [record.getMessage() for record in caplog.records]
    [oversized_warning] = [message for message in messages if "HUGE.md" in message]
    assert "HUGE-RULES" not in oversized_warning
    assert any("BINARY.md" in message for message in messages)
    # Default layout: memory before Working Project; AGENTS.md before CONTEXT.md.
    assert prompt.index("<memory>") < prompt.index("AGENTS.md") < prompt.index("CONTEXT.md")
    assert {path for path, _stamp in read_paths} == {
        (workspace / "SOUL.md").resolve(),
        (workspace / "MEMORY.md").resolve(),
        (repo / "AGENTS.md").resolve(),
        (repo / "CONTEXT.md").resolve(),
    }


@pytest.mark.parametrize("denied", [(), ("read", "memory")], ids=["offered", "withheld"])
def test_epoch_snapshots_point_to_tools_only_when_the_agent_policy_offers_them(
    workspace: Path, tmp_path: Path, denied: tuple[str, ...]
) -> None:
    # Chat renders these snapshots before a request exists, so the Agent's live Tool
    # policy decides whether a cut SOUL, Project file or Memory section names the
    # Tool that shows the rest. A cut file is never reported as read.
    (workspace / "SOUL.md").write_bytes(b"SOUL-START " + b"x" * INLINE_FILE_MAX_BYTES)
    (workspace / "MEMORY.md").write_text(
        "".join(f"- Fact {index}: {'y' * 990}\n" for index in range(5)), encoding="utf-8"
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_bytes(b"RULES-START " + b"x" * INLINE_FILE_MAX_BYTES)
    agent = replace(
        _agent(workspace, memory_prompt_mode=MEMORY_PROMPT_MODE_AGENT),
        tool_access=ToolAccess(mode="all", denied=denied),
    )
    context = ProjectPromptContext.from_project("vbot", "vBot", repo, ["AGENTS.md"])
    manager = _manager(tmp_path)
    reads: list[FileRead] = []

    soul = manager.render_soul(agent, on_read=reads.append)
    working_project = manager.render_working_project_context(agent, context, on_read=reads.append)
    memory = manager.render_memory_files(agent, on_read=reads.append)

    offered = not denied
    assert ("`read`" in soul) is offered
    assert (model_path(workspace / "SOUL.md") in soul) is offered
    assert ("`read`" in working_project) is offered
    assert (model_path(repo / "AGENTS.md") in working_project) is offered
    assert ("`memory`" in memory) is offered
    assert "SOUL-START" not in soul
    assert "RULES-START" not in working_project
    assert "Fact 0" in memory
    assert "Fact 4" not in memory
    assert reads == []


def test_working_project_context_uses_exact_rooted_agent_frame(tmp_path: Path) -> None:
    repo = tmp_path / "second-brain"
    repo.mkdir()
    (repo / "AGENTS.md").write_text("Team rules", encoding="utf-8")
    wiki_dir = repo / "wiki"
    wiki_dir.mkdir()
    (wiki_dir / "index.md").write_text("Wiki index", encoding="utf-8")
    manager = _manager(tmp_path)
    agent = _agent("", memory_prompt_mode=MEMORY_PROMPT_MODE_OFF)
    context = ProjectPromptContext.from_project(
        "second-brain",
        "Second Brain",
        repo,
        ["AGENTS.md", "wiki/index.md"],
    )
    read_paths: list[FileRead] = []

    snapshot = manager.render_working_project_context(agent, context, on_read=read_paths.append)

    assert snapshot == (
        "## Working Project\n\n"
        "- Project: `Second Brain`\n"
        "- Project ID: `second-brain`\n"
        f"- Your Project Workspace (your working directory): `{model_path(repo)}`\n\n"
        "### Project Context\n\n"
        "Follow the instructions in any files included below and use their contents as "
        "context for all work in this Project Workspace.\n\n"
        "<project_context>\n"
        ' <file name="AGENTS.md">\n'
        "Team rules\n"
        " </file>\n\n"
        ' <file name="wiki/index.md">\n'
        "Wiki index\n"
        " </file>\n"
        "</project_context>"
    )
    assert [path for path, _stamp in read_paths] == [
        (repo / "AGENTS.md").resolve(),
        (repo / "wiki" / "index.md").resolve(),
    ]

    (repo / "AGENTS.md").write_text("Changed rules", encoding="utf-8")
    rebuild_reads: list[FileRead] = []
    prompt = manager.build_system_prompt(
        agent,
        project_context=context,
        working_project_context=snapshot,
        read_paths=rebuild_reads,
    )

    assert snapshot in prompt
    assert "Changed rules" not in prompt
    assert rebuild_reads == []


def test_working_project_template_preserves_plain_metadata_and_file_placeholders(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "research & development"
    repo.mkdir()
    (repo / "CONTEXT.md").write_text(
        "Keep {project_name}, {project_workspace}, and $project_name literal.",
        encoding="utf-8",
    )
    manager = _manager(tmp_path)
    context = ProjectPromptContext.from_project(
        "research-and-development",
        "Research & Development",
        repo,
        ["CONTEXT.md"],
    )

    snapshot = manager.render_working_project_context(_agent(""), context)

    assert "Research & Development" in snapshot
    assert model_path(repo) in snapshot
    assert "&amp;" not in snapshot
    assert "Keep {project_name}, {project_workspace}, and $project_name literal." in snapshot


def test_legacy_working_project_placeholders_are_not_resolved(tmp_path: Path) -> None:
    legacy = "Legacy $project_name $project_id $project_workspace $project_files"
    manager = _manager(
        tmp_path,
        storage=StubStorage({"working_project.md": legacy}),
    )
    context = ProjectPromptContext.from_project("vbot", "vBot", tmp_path, [])

    snapshot = manager.render_working_project_context(_agent(""), context)

    assert snapshot == legacy


def test_render_project_files_one_source_for_reminder_and_prompt(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_text("Team rules", encoding="utf-8")
    manager = _manager(tmp_path)
    agent = _agent(tmp_path / "empty-ws", memory_prompt_mode=MEMORY_PROMPT_MODE_OFF)
    context = ProjectPromptContext.from_project("vbot", "vBot", repo, ["AGENTS.md"])

    rendered = manager.render_project_files(context, tool_available=lambda _name: False)
    in_prompt = manager.build_system_prompt(agent, project_context=context)

    assert rendered == '<file name="AGENTS.md">\nTeam rules\n</file>'
    assert ' <file name="AGENTS.md">\nTeam rules\n </file>' in in_prompt


@pytest.mark.parametrize("source", ["extension", "static-extension", "temporary-session"])
def test_dynamic_block_membership_and_position_stay_pinned_after_reload(
    tmp_path: Path, source: str
) -> None:
    from core.chat._prompt_block_epoch import PromptBlockPin
    from core.prompts import BlockDefinition

    temporary = source == "temporary-session"

    def definition(name: str, text: str, rank: int) -> BlockDefinition:
        return BlockDefinition(
            id=f"extension_session:{name}" if temporary else f"extension:{name}",
            owner="always" if temporary else "extension:probe",
            kind="data",
            default_rank=rank,
            **(
                {"default_text": text}
                if source != "extension"
                else {"render": lambda _context: text}
            ),
        )

    original = definition("z", "ORIGINAL SENTINEL", 3)
    storage = StubStorage({})
    manager = _manager(
        tmp_path,
        storage=storage,
        block_definitions=() if temporary else [original],
        loaded_extensions=["probe"],
    )
    agent = _agent("")
    order: list[str] = []
    request_blocks = [original] if temporary else []
    blocks = manager.render_dynamic_blocks(
        agent, request_block_definitions=request_blocks, block_order=order
    )
    assert {name for _, name in storage.reads} <= {"channels.md"}
    storage.reads.clear()
    assert manager.render_dynamic_blocks(
        agent, request_block_definitions=request_blocks, block_ids={original.id}
    ) == {original.id: blocks[original.id]}
    assert not storage.reads
    previously_live = manager.render_dynamic_blocks(
        agent, request_block_definitions=request_blocks, static_contributions_only=True
    )
    assert (original.id in previously_live) == (source != "extension")
    pin = PromptBlockPin.start(blocks, order=order)
    # Persistence sorts object keys; the explicit layout order must survive it.
    import json

    stored = PromptBlockPin.from_payload(json.loads(json.dumps(pin.to_payload(), sort_keys=True)))
    assert stored is not None
    first = manager.build_system_prompt(
        agent,
        request_block_definitions=request_blocks,
        pinned_blocks=stored.texts(),
        pinned_block_order=stored.order,
    )
    assert "ORIGINAL SENTINEL" in first

    changed = definition("z", "CHANGED SENTINEL", 99_999)
    added = definition("a", "ADDED SENTINEL", 1)
    for live in ([added, changed], []):
        manager.update_block_definitions(
            [] if temporary else live, loaded_extensions=["probe"] if live else []
        )
        rendered = manager.build_system_prompt(
            agent,
            request_block_definitions=live if temporary else [],
            pinned_blocks=stored.texts(),
            pinned_block_order=stored.order,
        )
        assert rendered == first


@pytest.mark.parametrize("pinned", [False, True], ids=["project-registry", "pinned-catalog"])
def test_static_contributions_snapshot_uses_the_same_scoped_inputs_as_assembly(
    tmp_path: Path, pinned: bool
) -> None:
    from core.prompts import BlockDefinition

    manager = _manager(
        tmp_path,
        storage=StubStorage({}),
        skills=StubSkills([StubSkill("global", "GLOBAL_SENTINEL")]),
        block_definitions=[
            BlockDefinition(
                id="extension:catalog",
                owner="always",
                kind="text",
                default_text="{generated:skill_catalog}\nEffort: {thinking_effort}",
            )
        ],
    )
    agent = replace(_agent(""), thinking_effort="high")
    project_skills = StubSkills([StubSkill("project", "PROJECT_SENTINEL")])
    catalog = PinnedSkillCatalog(catalog_text="PINNED_SENTINEL") if pinned else None
    expected = manager.build_system_prompt(
        agent, skill_registry=project_skills, skill_catalog=catalog, thinking_effort="low"
    )
    order: list[str] = []
    captured = manager.render_dynamic_blocks(
        agent,
        skill_registry=project_skills,
        skill_catalog=catalog,
        thinking_effort="low",
        block_order=order,
    )
    actual = manager.build_system_prompt(
        agent,
        skill_registry=project_skills,
        skill_catalog=catalog,
        thinking_effort="low",
        pinned_blocks={key: value.text for key, value in captured.items()},
        pinned_block_order=order,
    )
    assert actual == expected
    assert ("PINNED_SENTINEL" if pinned else "PROJECT_SENTINEL") in actual
    assert "GLOBAL_SENTINEL" not in actual and "Effort: low" in actual
