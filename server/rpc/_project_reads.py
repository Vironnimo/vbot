"""Project listings, Team scans and post-write previews pinned to the repository binding."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

from core.computers.ssh import SshDirectory
from core.projects import (
    Project,
    main_instruction_file,
)
from core.projects.scan_report import ScanFinding, ScanReport
from core.projects.sources import (
    AgentProfile,
    ScanResult,
)
from core.projects.store import ProjectRepositoryChangedError, RepositoryBinding
from core.utils.logging import get_logger
from core.utils.ssh_authority import (
    matches_working_directory,
    ssh_work_authority,
)
from core.utils.workers import OwnerWorkerPools
from server.rpc._project_sources import _repository_workers
from server.rpc.error_mapping import _map_expected_error
from server.rpc.validation import (
    _optional_bool,
    _reject_unsupported,
    _required_string,
    rpc_request_fields,
)

JsonObject = dict[str, Any]
_LOGGER = get_logger("server.rpc.projects")
_ANCHOR_READS = OwnerWorkerPools[str](name="project-anchor-rpc", max_workers=1)
_PROJECT_STATUS = OwnerWorkerPools[RepositoryBinding](name="project-status", max_workers=1)
_PROJECT_SCANS = OwnerWorkerPools[tuple[str, str, SshDirectory | None]](
    name="project-preview", max_workers=1
)


async def _list_projects(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("project.list"), "project.list")
    include_scan = _optional_bool(params, "include_scan", default=False)
    try:
        result: JsonObject = await state.runtime.projects.read_catalog_projection(
            partial(_ordered_projects_payload, state, include_scan=include_scan), allow_partial=True
        )
        return result
    except Exception as exc:
        raise _map_expected_error(exc) from exc


def _listed_project(project: Project) -> tuple[Project, JsonObject]:
    if project.ssh_directory is not None:
        project = replace(project, source_snapshot=project.cached_repository_root)
    return project, _project_response(project)


async def _ordered_projects_payload(state: Any, listing: Any, include_scan: bool) -> JsonObject:
    """Project quick status does not queue behind a full scan of the same repository."""

    async def row(project: Project) -> JsonObject:
        binding = (project.cwd, project.ssh_directory)
        pinned, payload = await _PROJECT_STATUS.for_owner(binding).run(_listed_project, project)
        if include_scan:
            can_scan = pinned.ssh_directory is None or pinned.source_snapshot is not None
            payload["scan"] = (
                await _repository_workers(*binding).run(_cached_scan_preview, state, pinned)
                if can_scan
                else None
            )
        return payload

    authority = ssh_work_authority()
    rows = await asyncio.gather(
        *(
            row(project)
            for project in listing.projects
            if matches_working_directory(authority, project.ssh_directory)
        )
    )
    return {
        "projects": rows,
        "order_revision": listing.order_revision,
        **({"incomplete": True} if listing.incomplete else {}),
    }


def _cached_scan_preview(state: Any, project: Project) -> JsonObject | None:
    """Return one Project's cached Team + report, or ``None`` when its repo is unreadable.

    The list never re-scans a repository already scanned (``project.show`` does), so
    an accessor can show every Project's Team without walking every repo each time.
    """
    resolver = state.runtime.agent_resolver
    try:
        result = resolver.cached_scan(project)
    except OSError as exc:
        _LOGGER.warning(
            "Project Team scan failed while listing (project=%s error=%s)",
            project.project_id,
            type(exc).__name__,
        )
        return None
    return _scan_response(resolver, result, project)


async def _show_project(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("project.show"), "project.show")

    project_id = _required_string(params, "project_id")
    # Open is a full per-project refresh point. The Team is re-scanned on every
    # show and this Project's Skills are rescanned, so the skill pool — and the
    # next resolve's effective skills — reflect the current repo together: a skill
    # newly added under .opencode/skills surfaces here just like a newly added repo
    # agent does. Runs never call project.show, so per-run caching is unaffected.
    # Read global sources too so hand-edited Skills reach the opt-in pool. Pickers
    # open every Project at once; starting the global rescan with the Source
    # refresh lets those opens share it. An unchanged global catalog or Project
    # Skill rescan leaves the cached registries intact.
    reload_skills = getattr(state.runtime, "reload_skills_async", None)
    reloading = (
        asyncio.ensure_future(reload_skills(only_if_changed=True))
        if callable(reload_skills)
        else None
    )
    store = state.runtime.projects
    try:
        while True:
            binding = await _ANCHOR_READS.for_owner(project_id).run(
                store.repository_binding, project_id
            )
            workers = _repository_workers(*binding)
            try:
                project = await workers.run(store.refresh_sources, project_id, binding=binding)
                if reloading is not None:
                    await reloading
                return await workers.run(
                    store.read_projection,
                    project_id,
                    partial(_show_refreshed, state, project),
                    binding=binding,
                )
            except ProjectRepositoryChangedError:
                continue
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    finally:
        if reloading is not None:
            await reloading


def _show_refreshed(state: Any, refreshed: Project, current: Project) -> JsonObject:
    if (current.auto_load, current.sources) != (refreshed.auto_load, refreshed.sources):
        raise ProjectRepositoryChangedError
    return _project_show_response(
        state, replace(current, source_snapshot=refreshed.source_snapshot)
    )


def _project_show_response(state: Any, project: Project) -> JsonObject:
    refresh_project_skills = getattr(state.runtime, "refresh_project_skills", None)
    if callable(refresh_project_skills):
        refresh_project_skills(project)
    scan = _scan_preview(state, project)
    return {"project": _project_response(project), "scan": scan}


async def _saved_project_projection(state: Any, project: Project) -> JsonObject:
    binding = (project.cwd, project.ssh_directory)
    store = state.runtime.projects
    try:
        while True:
            scans = _PROJECT_SCANS.for_owner((project.project_id, *binding))
            try:
                return await scans.run(
                    store.read_projection,
                    project.project_id,
                    partial(_saved_project_view, state),
                    binding=binding,
                )
            except ProjectRepositoryChangedError:
                binding = await _ANCHOR_READS.for_owner(project.project_id).run(
                    store.repository_binding, project.project_id
                )
    except Exception as exc:
        raise _map_expected_error(exc) from exc


def _saved_project_view(state: Any, project: Project) -> JsonObject:
    """Render the committed Project and its current repository preview together."""
    scan = _scan_saved_project(state, project)
    return {"project": _project_response(project), "scan": scan}


def _scan_preview(state: Any, project: Project) -> JsonObject:
    """Scan one project into the agent-facing Team + report preview."""
    resolver = state.runtime.agent_resolver
    result = resolver.scan_project_report(project)
    response = _scan_response(resolver, result, project)
    response["skills"] = _project_skill_pool(state, project.project_id)
    return response


def _scan_saved_project(state: Any, project: Project) -> JsonObject | None:
    """A transient repository read cannot undo a committed configuration write."""
    try:
        return _scan_preview(state, project)
    except OSError as error:
        _LOGGER.warning(
            "Could not scan saved Project (project=%s error=%s)",
            project.project_id,
            type(error).__name__,
        )
        return None


def _project_skill_pool(state: Any, project_id: str) -> list[JsonObject]:
    """Return the Project's own scanned Skills for the Skill selection editor.

    Project Skills are active unless listed in ``skills_project_disabled``;
    policy-disabled Skills are absent. Each entry carries ``{"name",
    "description"}`` so rows can show descriptions on hover.

    Guarded with ``getattr`` so a minimal test runtime without the skill seam
    degrades to an empty list rather than raising.
    """
    project_skill_pool = getattr(state.runtime, "project_skill_pool", None)
    pool = project_skill_pool(project_id) if callable(project_skill_pool) else []
    return [
        {"name": skill.name, "description": getattr(skill, "description", "")} for skill in pool
    ]


def _project_response(project: Project) -> JsonObject:
    root = project.cached_repository_root
    exists = root.is_dir() if root is not None else None
    return {
        "project_id": project.project_id,
        "display_name": project.display_name,
        "cwd": project.cwd,
        **({"ssh_directory": project.ssh_directory.to_dict()} if project.ssh_directory else {}),
        "cwd_exists": exists,
        "default_agent": project.default_agent,
        "default_model": project.default_model,
        "default_temperature": project.default_temperature,
        "default_thinking_effort": project.default_thinking_effort,
        "default_top_p": project.default_top_p,
        "sources": [item.to_dict() for item in project.sources],
        "model_mappings": dict(project.model_mappings),
        "auto_instructions": project.auto_instructions,
        "auto_load": list(project.auto_load),
        "folder_instructions": project.folder_instructions,
        "memory_enabled": project.memory_enabled,
        "instruction_status": _instruction_status(project, root if exists else None),
        "context_commands": list(project.context_commands),
        "skills_project_disabled": list(project.skills_project_disabled),
        "created_at": project.created_at,
        "updated_at": project.updated_at,
    }


def _instruction_status(project: Project, root: Path | None) -> JsonObject:
    """Which file is the main instruction file and which additional files are missing.

    The main file is reported while automatic loading is off too, so the Projects
    view can say what switching it on would load. Blocking.
    """
    return {
        "main_file": main_instruction_file(root) if root is not None else None,
        "missing": [
            name for name in project.auto_load if root is None or not (root / name).is_file()
        ],
    }


def _scan_response(resolver: Any, result: ScanResult, project: Project) -> JsonObject:
    return {
        "team": [
            _team_member_response(resolver, member, project, result.team) for member in result.team
        ],
        "report": _report_response(result.report, project),
        "sources": list(result.sources),
        "shadowed": [
            _team_member_response(resolver, member, project, result.team)
            for member in result.shadowed
        ],
    }


def _team_member_response(
    resolver: Any, member: AgentProfile, project: Project, team: list[AgentProfile]
) -> JsonObject:
    return {
        "agent_id": member.agent_id,
        "display_name": member.display_name,
        "description": member.description,
        "model": member.model,
        "temperature": member.temperature,
        "top_p": member.top_p,
        "thinking_effort": member.thinking_effort,
        "source": member.source,
        "status": member.status,
        "available": member.unavailable_reason is None,
        "translations": [item.to_dict() for item in member.translations],
        "unavailable_reason": member.unavailable_reason,
        "source_path": project.source_path(member.source_path),
        # The vBot Tools this agent's repository definition turns off, sorted.
        "denied_tools": sorted(member.denied_tools),
        "tools": resolver.effective_tools_for_member(project, member, team),
        # The agent's override object (vBot-owned, the top tier of each chain), or
        # null when this agent has none — the Projects tab renders/clears it per row.
        "overrides": project.overrides.get(member.agent_id) or None,
        # The On-demand Tools setting the agent inherits for each part its
        # ``tool_loading`` override does not set, both parts complete.
        "tool_loading_default": resolver.inherited_tool_loading(),
        # The Permission Rules the agent inherits for each part its
        # ``permission_rules`` override does not set: the shared default restricted
        # by the repository's rules; null for full access.
        "permission_rules_default": resolver.inherited_permission_rules(member),
        # Per run field, the effective value + winning tier (override / agent /
        # project_default / global_default / null), computed from the already-scanned
        # member so the team listing never re-scans per member.
        "effective": resolver.effective_config_for_member(project, member),
    }


def _report_response(report: ScanReport, project: Project) -> JsonObject:
    return {
        "clean": report.is_clean,
        "findings": [_finding_response(finding, project) for finding in report.findings],
    }


def _finding_response(finding: ScanFinding, project: Project) -> JsonObject:
    return {
        "type": finding.type.value,
        "detail": finding.detail,
        "agent_id": finding.agent_id,
        "source_path": project.source_path(finding.source_path)
        if finding.source_path is not None
        else None,
    }
