"""Shared fixtures for terminal Tool tests: a fake-PTY manager and Agent calls."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Collection
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio

from core.permissions import CommandChecker, PermissionBoundary
from core.projects import ProjectStore
from core.storage.temp_files import TemporaryFileManager
from core.subagents import SubAgentTree
from core.tools.scratch_areas import ScratchAreas
from core.tools.terminal import TERMINAL_TOOL_NAME, register_terminal_tool
from core.tools.terminal_manager import TerminalManager, TerminalRenderHost
from core.tools.tools import JsonObject, ToolContext, ToolRegistry, tool_failure_for_exception
from tests.core.tools.terminal_manager_helpers import TEST_START_WAIT_SECONDS, AdapterFactory

# The credentials vBot knows; a Terminal under Permission Rules starts without them.
KNOWN_CREDENTIALS = frozenset({"OPENAI_API_KEY"})


@pytest_asyncio.fixture
async def manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[TerminalManager, AdapterFactory]]:
    factory = AdapterFactory()
    manager = TerminalManager(
        adapter_factory=factory,
        program_probe=lambda _pid, _program: False,
        render_host=TerminalRenderHost.in_process(),
        temporary_files=TemporaryFileManager(
            tmp_path / "temp", retention={"terminals": timedelta(hours=1)}
        ),
        sweep_interval_seconds=3600,
        activity_quiet_seconds=0.03,
        idle_seconds=0.06,
        start_wait_seconds=TEST_START_WAIT_SECONDS,
        credential_names=lambda: KNOWN_CREDENTIALS,
    )
    # A silent fake emits nothing until the test gets the terminal id. Its
    # startup wait can only expire. The clocked startup tests exercise that
    # deadline, and fakes with initial output still wait for the real reader.
    wait_for_startup = manager.wait_for_startup

    async def wait_for_output(terminal_id: str) -> None:
        if factory.initial_output is not None:
            await wait_for_startup(terminal_id)

    monkeypatch.setattr(manager, "wait_for_startup", wait_for_output)
    manager.start()
    try:
        yield manager, factory
    finally:
        await manager.aclose()


def make_context(
    tmp_path: Path,
    *,
    session_id: str = "session-a",
    result_persisted_hook: Callable[[Callable[[], None]], None] | None = None,
    offered_tools: Collection[str] | None = None,
    permissions: PermissionBoundary | None = None,
) -> ToolContext:
    """A terminal call's context; *offered_tools* are the Tools the Model was shown."""
    return ToolContext(
        agent_id="agent-a",
        session_id=session_id,
        run_id="run-a",
        tool_call_id="call-a",
        tool_name=TERMINAL_TOOL_NAME,
        tool_call_index=0,
        workspace=tmp_path,
        vbot_root=tmp_path,
        data_root=tmp_path,
        cwd=tmp_path,
        project_id="project-a",
        result_persisted_hook=result_persisted_hook,
        offered_tools=offered_tools,
        permissions=PermissionBoundary.UNRESTRICTED if permissions is None else permissions,
    )


async def call(
    manager: TerminalManager,
    context: ToolContext,
    arguments: JsonObject,
    projects: ProjectStore | None = None,
    *,
    subagents: SubAgentTree | None = None,
    scratch_areas: ScratchAreas | None = None,
    command_checker: CommandChecker | None = None,
) -> JsonObject:
    """Run one Agent call the way the Tool executor does.

    The registered Tool normalizes other harnesses' spellings and validates the
    contract before the handler runs; the executor turns a refused call into the
    ``invalid_arguments`` result the Agent reads. The Run may call the Tools the
    context offers besides terminal. *subagents* reports the caller's Sub-Agent
    Sessions.
    """
    registry = ToolRegistry()
    register_terminal_tool(
        registry,
        manager,
        projects if projects is not None else ProjectStore(context.data_root),
        subagents=subagents,
        scratch_areas=scratch_areas,
        command_checker=command_checker,
    )
    allowed = sorted({TERMINAL_TOOL_NAME, *(context.offered_tools or ())})
    try:
        # Grants and permission rechecks belong only to this Tool call.
        return await registry.dispatch(replace(context), arguments, allowed)
    except Exception as error:
        return tool_failure_for_exception(context.tool_name, error)


def details(
    manager: TerminalManager, tmp_path: Path, arguments: JsonObject, result: JsonObject
) -> list[JsonObject]:
    """Return the detail blocks the user sees for one terminal call."""
    registry = ToolRegistry()
    register_terminal_tool(registry, manager, ProjectStore(tmp_path))
    shown: list[JsonObject] = registry.display_for_call(
        TERMINAL_TOOL_NAME, arguments, result=result
    )["details"]
    return shown
