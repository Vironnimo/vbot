"""The immutable Session profile and private grants of a native Factory participant."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from core.agents.temporary import TemporaryAgentConfig
from core.tools.availability import ToolAccess

from ._job_agent_text import (
    JOB_PRIVATE_TOOLS,
    JOB_STATUS_TOOL_NAME,
    LEADER_JOBS_TOOL_NAME,
    build_job_run_instructions,
)
from ._native_agent_text import PRIVATE_TOOLS, native_instructions
from ._public_tool import PUBLIC_TOOL_NAME
from .store import FactoryError

type Json = dict[str, Any]

BOARD = "factory_board"
ASSIGNMENTS = "factory_assignments"
PRIVATE = set(JOB_PRIVATE_TOOLS) | set(PRIVATE_TOOLS) | {BOARD, ASSIGNMENTS}


def grants_for(factory: Json, member: Json, participant: Json | None) -> set[str]:
    grants = {BOARD} if participant else set()
    if factory["leader_member_id"] == member["id"]:
        grants.update((*PRIVATE_TOOLS, LEADER_JOBS_TOOL_NAME, ASSIGNMENTS))
    return grants


def session_config(
    project: Json,
    factory: Json,
    member: Json,
    *,
    participant: Json | None,
    topic: Json | None,
    jobs_context: str,
    job_run: Json | None = None,
) -> TemporaryAgentConfig:
    boundary = factory.get("config", {})
    local = member.get("config", {})
    independent = bool(participant and participant["independent"])
    grants = (
        {JOB_STATUS_TOOL_NAME} if job_run is not None else grants_for(factory, member, participant)
    )
    denied = (PRIVATE | {PUBLIC_TOOL_NAME}) - grants
    allowed: set[str] | None = set() if independent else None
    for settings in (boundary, local):
        denied.update(settings.get("denied_tools", []))
        if "allowed_tools" in settings:
            selection = set(settings["allowed_tools"])
            allowed = selection if allowed is None else allowed & selection
    if denied & grants:
        raise FactoryError(
            "private_tool_unavailable", "The Session requires a denied Factory Tool."
        )
    ceiling_skills = boundary.get("allowed_skills", ["*"])
    local_skills = local.get("allowed_skills", ["*"])
    skills = (
        local_skills
        if "*" in ceiling_skills
        else ceiling_skills
        if "*" in local_skills
        else [name for name in local_skills if name in ceiling_skills]
    )
    return TemporaryAgentConfig(
        model="",
        cwd=Path(project["cwd"]),
        tool_access=ToolAccess(
            mode="all" if allowed is None else "selected",
            allowed=tuple(sorted((allowed | grants) - denied)) if allowed is not None else (),
            denied=tuple(sorted(denied)),
            fixed=allowed is not None,
            exact=independent,
        ),
        private_tools=sorted(grants),
        allowed_skills=[] if independent else skills,
        project_memory_enabled=not independent,
        personal_memory_enabled=not independent,
        tools={} if independent else {**boundary.get("tools", {}), **local.get("tools", {})},
        name=member.get("name") or member.get("role") or member["agent_id"],
        instructions=build_job_run_instructions(factory, member, job_run)
        if job_run is not None
        else native_instructions(
            factory,
            member,
            jobs_context=jobs_context,
            topic=topic,
            participant=participant,
        ),
        identity_agent=member["agent_id"],
        identity_incarnation=member["agent_proof"],
        model_override=(participant or {}).get("model") or None,
        thinking_effort_override=(participant or {}).get("thinking_effort") or None,
        permission_ceiling=boundary.get("permission_ceiling"),
        permission_ceiling_profile=boundary.get("permission_ceiling_profile"),
    )
