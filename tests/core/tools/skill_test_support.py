"""Harness for the ``skill`` Tool: register it over a Skill registry and dispatch calls."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from core.computers.ssh import SshDirectory
from core.permissions import PermissionBoundary
from core.runs import RunKind
from core.skills.skills import SkillRegistry
from core.tools import (
    SKILL_TOOL_NAME,
    ToolContext,
    ToolRegistry,
    ToolSkillActivationHook,
    register_skill_tool,
)
from core.tools.skill import ArchivedSkillResolver, BackgroundProtectionResolver

RegistryResolver = Callable[[str | None, str | None], SkillRegistry]


class SkillTool:
    """The registered ``skill`` Tool, called through registry dispatch like the executor."""

    def __init__(
        self,
        workspace: Path,
        registry: SkillRegistry | RegistryResolver,
        refresh: Callable[[], None] = lambda: None,
        archived: ArchivedSkillResolver | None = None,
        protection: BackgroundProtectionResolver | None = None,
    ) -> None:
        self.workspace = workspace
        resolver = (
            (lambda _project_id, _agent_id: registry)
            if isinstance(registry, SkillRegistry)
            else registry
        )
        self.tools = ToolRegistry()
        register_skill_tool(self.tools, resolver, refresh, archived, protection)

    def details(self, arguments: dict[str, object], result: dict[str, Any]) -> list[Any]:
        """Return the detail blocks the user sees for one call."""
        shown: list[Any] = self.tools.display_for_call(SKILL_TOOL_NAME, arguments, result=result)[
            "details"
        ]
        return shown

    def call(
        self,
        arguments: dict[str, object],
        *,
        activation_hook: ToolSkillActivationHook | None = None,
        allowed_tools: tuple[str, ...] = (SKILL_TOOL_NAME,),
        ssh_directory: SshDirectory | None = None,
        project_id: str | None = None,
        allowed_skills: list[str] | None = None,
        run_kind: RunKind | None = None,
        skill_agent_id: str | None = None,
        programmatic: bool = False,
    ) -> dict[str, Any]:
        """Call the Tool as ``coder``; ``skill_agent_id`` binds a Librarian Session."""
        context = ToolContext(
            agent_id="coder",
            skill_agent_id=skill_agent_id,
            programmatic=programmatic,
            session_id="session-one",
            run_id="run-one",
            tool_call_id="call-one",
            tool_name=SKILL_TOOL_NAME,
            tool_call_index=0,
            workspace=self.workspace,
            vbot_root=self.workspace,
            data_root=self.workspace,
            project_id=project_id,
            # Outside a rooted project run the effective Skill project equals project_id.
            skill_project_id=project_id,
            skill_activation_hook=activation_hook,
            ssh_directory=ssh_directory,
            allowed_skills=["*"] if allowed_skills is None else allowed_skills,
            run_kind=run_kind,
            permissions=PermissionBoundary.UNRESTRICTED,
        )
        result = asyncio.run(self.tools.dispatch(context, arguments, allowed_tools))
        return cast(dict[str, Any], result)
