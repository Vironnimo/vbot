"""Project RPC handlers: ``project.add/list/show/set/rm/reorder`` plus the scan preview.

A Project is a first-class backend entity (see GLOSSARY → Project): a stable
``project_id`` slug, a changeable display name, a repo ``cwd``, optional
project-default agent/model pointers, an ``auto_load`` file list, and a Team
scanned live from the repo. These handlers are the agent-facing surface over the
:class:`core.projects.ProjectStore` anchor lifecycle and the
:class:`core.projects.AgentResolver` scan preview.

Addressing is Option 1 (plan requirement): the ``project_id`` is an explicit
param, never an ``agent@projekt`` string parsed here. The ``agent@projekt`` outer
spelling belongs to the session/chat RPC entry, not to this module.

**Scan preview.** ``project.add`` and ``project.show`` return a ``scan`` block —
the Team (callable agents discovered in the repo) plus the report (everything
unclean under what exists: bad/unconfigured model, slug collision, unslugifiable
or unslugifiable name).
``add`` returns it for the just-created project; ``show`` re-scans live (the repo
is the source of truth, no copy drift). An empty folder yields an empty team and
a clean report — that is a valid Project, not an error. ``project.list`` with
``include_scan`` attaches each Project's cached ``scan`` (Team + report, without
the skill pool): it scans a repo only the first time, so a picker can show every
Team cheaply; ``scan`` is ``null`` when the repo cannot be read.

**Remove lock.** ``project.rm`` moves the anchor and the Project's Sessions into
an archive entry (never the repo) unless the Project is in use: an atomic Run
Admission Guard covers Project-anchored work and Identity Sessions working in the
Project (``RPC_ERROR_PROJECT_BUSY``), while the Agent-reference lock covers
automation references and default-Project updates (``RPC_ERROR_PROJECT_IN_USE``).
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any
from weakref import WeakValueDictionary

from core.archive import ArchiveSubjectInUseError
from core.computers.ssh import SshDirectory, SshError, SshSetupError
from core.permissions import normalize_permission_rules, permission_rules_to_dict
from core.projects import (
    Project,
    cwd_exists,
    main_instruction_file,
    normalize_cwd,
    slugify_project_id,
)
from core.projects.projects import (
    OVERRIDE_FIELDS,
    SshProjectAccessError,
    validate_ssh_project_inputs,
)
from core.projects.scan_report import ScanFinding, ScanReport
from core.projects.sources import (
    AgentProfile,
    ScanResult,
    adopt_folder_sources,
    detect_sources,
    normalize_sources,
)
from core.projects.store import ProjectRepositoryChangedError, RepositoryBinding
from core.runs import RunAdmissionBlockedError
from core.settings import (
    SettingsValidationError,
    validate_temperature,
    validate_thinking_effort,
    validate_top_p,
)
from core.tools.availability import normalize_tool_access
from core.tools.shell import check_ssh_workdir
from core.tools.tool_loading import normalize_tool_loading
from core.utils.context_commands import NEW_PROJECT_CONTEXT_COMMANDS, normalize_context_commands
from core.utils.ids import is_reserved_name, reserved_name_message
from core.utils.logging import get_logger
from core.utils.ssh_authority import (
    matches_working_directory,
    ssh_work_allowed,
    ssh_work_authority,
    ssh_work_scope,
)
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools, settle_before_cancelling
from server.events import RESOURCE_KIND_AGENTS, RESOURCE_KIND_PROJECTS, RESOURCE_KIND_SKILLS
from server.rpc._mutations import MutationHandler, serialized_mutation
from server.rpc._permission_profiles import (
    check_reviewed_rules,
    guard_profile_assignment,
    inline_profile_precondition,
    validate_profile_selection,
)
from server.rpc._session_execution import is_ssh_operator, require_ssh_operator, ssh_setup_rpc_error
from server.rpc.agent_refs import _agent_reference_lock
from server.rpc.archive_methods import not_purged, purge_permanently
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import (
    RPC_ERROR_INVALID_REQUEST,
    RPC_ERROR_PROJECT_BUSY,
    RPC_ERROR_PROJECT_IN_USE,
    RpcError,
)
from server.rpc.event_bridge import publish_archived_sessions, publish_resource_changed
from server.rpc.validation import (
    _optional_bool,
    _optional_string,
    _reject_unsupported,
    _required_string,
    _validate_string_list,
    rpc_request_fields,
)

JsonObject = dict[str, Any]
_LOGGER = get_logger("server.rpc.projects")
_MISSING = object()
_PROJECT_ORDER = BoundedWorkerPool(name="project-order", max_workers=1, daemon=True)
_ANCHOR_READS = OwnerWorkerPools[str](name="project-anchor-rpc", max_workers=1)
_REPOSITORY_READS = OwnerWorkerPools[tuple[str, str]](name="project-repository-rpc", max_workers=1)
_PROJECT_STATUS = OwnerWorkerPools[RepositoryBinding](name="project-status", max_workers=1)
_PROJECT_WRITES = OwnerWorkerPools[str](name="project-write", max_workers=1)
_PROJECT_SCANS = OwnerWorkerPools[tuple[str, str, SshDirectory | None]](
    name="project-preview", max_workers=1
)
_WRITE_LOCKS: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, int, str], asyncio.Lock] = (
    WeakValueDictionary()
)

# Project fields the Skill inventory shows: the Project's Skill directory and
# origin label, and which Skills the Project activates.
_SKILL_INVENTORY_FIELDS = frozenset(
    {
        "cwd",
        "ssh_directory",
        "display_name",
        "sources",
        "model_mappings",
        "skills_bundled_enabled",
        "skills_global_enabled",
        "skills_project_disabled",
    }
)


def _projects(state: Any) -> Any:
    return state.runtime.projects


def _agent_resolver(state: Any) -> Any:
    return state.runtime.agent_resolver


def _invalidate_project_caches(state: Any, project_id: str) -> None:
    """Drop discovery and Skill projections derived from a Project.

    Team membership depends on cwd and source format. SkillRuntime also embeds
    Project grants and labels in Identity registries. Refresh both after material
    Project edits so callers need not mirror either owner's cache dependencies.
    """
    _agent_resolver(state).invalidate_team_cache(project_id)
    invalidate_project_skills = getattr(state.runtime, "invalidate_project_skills", None)
    if callable(invalidate_project_skills):
        invalidate_project_skills(project_id)


async def _add_project(state: Any, params: JsonObject) -> JsonObject:
    project = await _PROJECT_WRITES.for_owner(_add_owner(params)).run(
        _add_project_record, state, params
    )
    publish_resource_changed(state, RESOURCE_KIND_PROJECTS)
    _LOGGER.info(
        "Project added (project=%s sources=%s)",
        project.project_id,
        len(project.sources),
    )
    return {"project": project}


# A bare cwd is a valid Project (GLOSSARY → Project; plan: "Minimal-Projekt = nur
# eine cwd"): the chosen format location's presence is surfaced in the scan
# preview's Team, never a hard add-time requirement, so add only validates that
# the folder exists and is not already claimed. Sources are detected from the
# repository unless an explicit ordered selection is supplied.
def _add_project_record(state: Any, params: JsonObject) -> Project:
    """Validate and create one Project on a worker thread."""
    _reject_unsupported(params, rpc_request_fields("project.add"), "project.add")

    remote = _checked_ssh_directory(params)
    cwd = remote.path if remote else _required_string(params, "cwd")
    if remote is None and not cwd_exists(cwd):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.cwd is not an existing directory: {cwd}",
        )

    display_name = _optional_string(params, "display_name")
    default_agent = _optional_string(params, "default_agent")
    default_model = _optional_string(params, "default_model")
    default_temperature = (
        _validate_default_temperature(params["default_temperature"])
        if "default_temperature" in params
        else None
    )
    default_thinking_effort = (
        _validate_default_thinking_effort(params["default_thinking_effort"])
        if "default_thinking_effort" in params
        else None
    )
    default_top_p = (
        _validate_default_top_p(params["default_top_p"]) if "default_top_p" in params else None
    )
    auto_load = _optional_auto_load(params)
    sources = (
        _project_sources(state, params["sources"], remote, cwd, auto_load, set())
        if "sources" in params
        else None
    )
    model_mappings = (
        _validated_model_mappings(state, params["model_mappings"])
        if "model_mappings" in params
        else None
    )
    auto_instructions = _optional_bool(params, "auto_instructions", default=True)
    folder_instructions = _optional_bool(params, "folder_instructions", default=True)
    memory_enabled = _optional_bool(params, "memory_enabled", default=True)
    skill_lists = {
        field: _string_list_field(params, field)
        for field in (
            "skills_bundled_enabled",
            "skills_global_enabled",
            "skills_project_disabled",
        )
        if field in params
    }
    resolved_display_name = display_name or (
        PurePosixPath(cwd).name or remote.host if remote else _display_name_from_cwd(cwd)
    )
    project_id = _slug_from_display_name(resolved_display_name)

    try:
        if remote is not None:
            validate_ssh_project_inputs(auto_load, sources or [])
        project: Project = _projects(state).create(
            project_id,
            resolved_display_name,
            cwd,
            ssh_directory=remote,
            default_agent=default_agent or "",
            default_model=default_model or "",
            default_temperature=default_temperature,
            default_thinking_effort=default_thinking_effort,
            default_top_p=default_top_p,
            sources=sources,
            model_mappings=model_mappings,
            auto_load=auto_load,
            auto_instructions=auto_instructions,
            folder_instructions=folder_instructions,
            memory_enabled=memory_enabled,
            context_commands=list(NEW_PROJECT_CONTEXT_COMMANDS),
            **skill_lists,
        )
    except OSError as error:
        if remote is None:
            raise
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"SSH Project inputs: {error}") from error
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return project


async def _list_projects(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("project.list"), "project.list")
    include_scan = _optional_bool(params, "include_scan", default=False)
    try:
        result: JsonObject = await _projects(state).read_catalog_projection(
            partial(_ordered_projects_payload, state, include_scan=include_scan), allow_partial=True
        )
        return result
    except Exception as exc:
        raise _map_expected_error(exc) from exc


def _repository_workers(cwd: str, remote: SshDirectory | None) -> BoundedWorkerPool:
    # A raw detect path may precede registration. Key it without a filesystem
    # lookup on the Event Loop; registered local paths are already canonical.
    owner = (
        ("ssh", remote.host)
        if remote
        else ("local", os.path.normcase(os.path.normpath(os.path.join(os.getcwd(), cwd))))
    )
    return _REPOSITORY_READS.for_owner(owner)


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
    return {"projects": rows, "order_revision": listing.order_revision}


async def _reorder_projects(state: Any, params: JsonObject) -> JsonObject:
    """Store the user's Project order: every registered Project id, in the new order.

    ``expected_revision`` is the ``order_revision`` the caller last read; a
    changed list or order refuses with ``project_order_conflict``. Answers like
    ``project.list`` without scans.
    """
    _reject_unsupported(params, rpc_request_fields("project.reorder"), "project.reorder")
    project_ids = _validate_string_list("project_ids", params.get("project_ids"))
    expected_revision = params.get("expected_revision")
    if (
        isinstance(expected_revision, bool)
        or not isinstance(expected_revision, int)
        or expected_revision < 0
    ):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.expected_revision must be a non-negative integer",
        )
    try:
        listing = await _PROJECT_ORDER.run(
            _projects(state).reorder, project_ids, expected_revision=expected_revision
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if listing.order_changed:
        publish_resource_changed(state, RESOURCE_KIND_PROJECTS)
        _LOGGER.debug("Project order updated (projects=%s)", ",".join(project_ids))
    return await _ordered_projects_payload(state, listing, False)


def _cached_scan_preview(state: Any, project: Project) -> JsonObject | None:
    """Return one Project's cached Team + report, or ``None`` when its repo is unreadable.

    The list never re-scans a repository already scanned (``project.show`` does), so
    an accessor can show every Project's Team without walking every repo each time.
    """
    resolver = _agent_resolver(state)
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
    store = _projects(state)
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


async def _set_project(state: Any, params: JsonObject) -> JsonObject:
    project_id = _required_string(params, "project_id")
    project, changed_fields = await _PROJECT_WRITES.for_owner(project_id).run(
        _update_project_record, state, project_id, params
    )
    # Publish Project edits with fresh derived state. Identity Skill registries
    # retain Project grants and display labels as well as scanned files, so a
    # registry is not merely a cwd/source-format cache. Keep callers independent
    # of which Project fields the discovery and Skill owners currently capture.
    if changed_fields:
        _invalidate_project_caches(state, project_id)
    publish_resource_changed(state, RESOURCE_KIND_PROJECTS)
    if _SKILL_INVENTORY_FIELDS.intersection(changed_fields):
        publish_resource_changed(state, RESOURCE_KIND_SKILLS)
    if changed_fields:
        _LOGGER.info(
            "Project updated (project=%s fields=%s)",
            project_id,
            ",".join(changed_fields),
        )
    return {"project": project}


def _update_project_record(
    state: Any, project_id: str, params: JsonObject
) -> tuple[Project, list[str]]:
    """Validate and apply one ``project.set`` on a worker thread; return the changed fields."""
    _reject_unsupported(params, rpc_request_fields("project.set"), "project.set")

    changes = _set_changes(params)
    if "model_mappings" in changes:
        changes["model_mappings"] = _validated_model_mappings(state, changes["model_mappings"])
    if not changes and "ssh_directory" not in params:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "project.set requires at least one field to change"
        )

    if "cwd" in changes and not cwd_exists(changes["cwd"]):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.cwd is not an existing directory: {changes['cwd']}",
        )

    try:
        current_project = _projects(state).get(project_id)
        if "ssh_directory" in params:
            changes["ssh_directory"] = _checked_ssh_directory(params)
        remote = changes.get(
            "ssh_directory", None if "cwd" in changes else current_project.ssh_directory
        )
        if remote is not None and "auto_load" in changes:
            try:
                validate_ssh_project_inputs(changes["auto_load"], changes.get("sources", []))
            except ValueError as error:
                raise RpcError(RPC_ERROR_INVALID_REQUEST, f"SSH Project inputs: {error}") from error
        if "sources" in changes:
            changes["sources"] = _project_sources(
                state,
                changes["sources"],
                remote,
                changes.get("cwd", current_project.cwd),
                changes.get("auto_load", current_project.auto_load),
                {source.id for source in current_project.sources},
            )
        project = _projects(state).update(project_id, **changes)
        before, after = current_project.to_dict(), project.to_dict()
        # A local cwd also clears the saved SSH target, even when the path
        # string on both hosts is identical.
        changed_fields = sorted(
            field
            for field in (before.keys() | after.keys()) - {"created_at", "updated_at"}
            if before.get(field) != after.get(field)
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return project, changed_fields


async def _set_override(state: Any, params: JsonObject) -> JsonObject:
    project_id = _required_string(params, "project_id")
    project, changed = await _PROJECT_WRITES.for_owner(project_id).run(
        _set_override_record, state, params
    )
    if changed:
        _publish_override_change(state)
    return {"project": project}


def _set_override_record(state: Any, params: JsonObject) -> tuple[Project, bool]:
    """Override one field (``model`` / ``temperature`` / ``top_p`` / …) for an agent.

    Validates the field name and its value before the store write: ``model`` through
    the same usable-model check the ``/model`` command uses (configured here + any
    pinned ``::connection`` allowed), ``temperature`` / ``top_p`` / ``thinking_effort`` through
    the canonical agent field validators. Returns the refreshed project + scan
    (``clear_override`` returns the same shape) and whether the stored value
    changed. No cache invalidation is needed — ``project.json`` is read fresh on
    every resolve.
    """
    _reject_unsupported(params, rpc_request_fields("project.set_override"), "project.set_override")

    project_id = _required_string(params, "project_id")
    agent_id = _required_string(params, "agent_id")
    field = _required_override_field(params)
    unbound = inline_profile_precondition(params, inline_rules=field == "permission_rules")

    try:
        current_project = _projects(state).get(project_id)
        value = _validate_override_value(
            state,
            field,
            params.get("value"),
            project=current_project,
        )
        previous_value = current_project.overrides.get(agent_id, {}).get(field, _MISSING)
        team = _agent_resolver(state).scan_project_report(current_project).team
        member = next((member for member in team if member.agent_id == agent_id), None)
        if member is None:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                f"agent '{agent_id}' is not on project '{project_id}' team",
            )
        if field in {"model", "thinking_effort"} and previous_value != value:
            _agent_resolver(state).preserve_agent_sessions(project_id, agent_id)
        if "expected_profile_rules" in params:
            _check_reviewed_override(
                state, params, current_project, member, field, value, clear=False
            )
        if field in {"permission_profile", "permission_rules"} and previous_value != value:
            _agent_resolver(state).preserve_agent_access(
                project_id,
                agent_id,
                current_project.overrides.get(agent_id, {}).get("permission_profile"),
            )
        project = _projects(state).set_override(
            project_id, agent_id, field, value, require_no_permission_profile=unbound
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    changed = project.overrides != current_project.overrides
    if changed:
        _LOGGER.info(
            "Project Agent override set (project=%s agent=%s field=%s)",
            project_id,
            agent_id,
            field,
        )
    return project, changed


def _check_reviewed_override(
    state: Any,
    params: JsonObject,
    project: Project,
    member: AgentProfile,
    field: str,
    value: Any,
    *,
    clear: bool,
) -> None:
    own = dict(project.overrides.get(member.agent_id, {}))
    if clear:
        own.pop(field, None)
    else:
        own.pop("permission_rules" if field == "permission_profile" else "permission_profile", None)
        own[field] = value
    expected_project = replace(project, overrides={**project.overrides, member.agent_id: own})
    effective = _agent_resolver(state).effective_config_for_member(expected_project, member)
    check_reviewed_rules(params, effective["permission_rules"])


async def _clear_override(state: Any, params: JsonObject) -> JsonObject:
    project_id = _required_string(params, "project_id")
    project, changed = await _PROJECT_WRITES.for_owner(project_id).run(
        _clear_override_record, state, params
    )
    if changed:
        _publish_override_change(state)
    return {"project": project}


def _clear_override_record(state: Any, params: JsonObject) -> tuple[Project, bool]:
    """Clear one overridden field for an agent; return the refreshed project and a change.

    Clearing an absent field (or the agent's last field, which removes the entry) is
    a no-op success. No cache invalidation is needed — ``project.json`` is read fresh
    on every resolve, so the dropped override takes effect on the next run.
    """
    _reject_unsupported(
        params, rpc_request_fields("project.clear_override"), "project.clear_override"
    )

    project_id = _required_string(params, "project_id")
    agent_id = _required_string(params, "agent_id")
    field = _required_override_field(params)
    try:
        current_project = _projects(state).get(project_id)
        had_override = field in current_project.overrides.get(agent_id, {})
        if "expected_profile_rules" in params:
            team = _agent_resolver(state).scan_project_report(current_project).team
            member = next((member for member in team if member.agent_id == agent_id), None)
            if member is None:
                raise RpcError(
                    RPC_ERROR_INVALID_REQUEST, "The reviewed Project Agent is unavailable."
                )
            _check_reviewed_override(
                state, params, current_project, member, field, None, clear=True
            )
        if had_override and field in {"model", "thinking_effort"}:
            _agent_resolver(state).preserve_agent_sessions(project_id, agent_id)
        if had_override and field in {"permission_profile", "permission_rules"}:
            _agent_resolver(state).preserve_agent_access(
                project_id, agent_id, current_project.overrides[agent_id].get("permission_profile")
            )
        project = _projects(state).clear_override(project_id, agent_id, field)
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    if had_override:
        _LOGGER.info(
            "Project Agent override cleared (project=%s agent=%s field=%s)",
            project_id,
            agent_id,
            field,
        )
    return project, had_override


def _publish_override_change(state: Any) -> None:
    """Invalidate the Project and its Team member's effective configuration.

    An override is the winning tier of the member's Model, Tool and Permission
    Rules resolution, so accessors showing that Agent (the Chat composer's
    Restricted badge among them) read it again.
    """
    publish_resource_changed(state, RESOURCE_KIND_PROJECTS)
    publish_resource_changed(state, RESOURCE_KIND_AGENTS)


def _saved_project_view(state: Any, project: Project) -> JsonObject:
    """Render the committed Project and its current repository preview together."""
    scan = _scan_saved_project(state, project)
    return {"project": _project_response(project), "scan": scan}


def _required_override_field(params: JsonObject) -> str:
    """Return the override field name, rejecting an unknown one as ``invalid_request``."""
    field = _required_string(params, "field")
    if field not in OVERRIDE_FIELDS:
        allowed = ", ".join(sorted(OVERRIDE_FIELDS))
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.field must be one of: {allowed}",
        )
    return field


def _validate_override_value(
    state: Any,
    field: str,
    value: Any,
    *,
    project: Project,
) -> Any:
    """Validate an override value against the field's rule; raise ``invalid_request`` on error.

    ``model`` reuses the ``/model`` usable-model gate (configured in this instance +
    any pinned connection allowed); ``temperature`` / ``top_p`` / ``thinking_effort`` reuse the
    canonical agent field validators (``""`` thinking effort forces the provider
    default). ``None`` is never a valid override value — clearing is
    ``project.clear_override``.
    """
    if field == "model":
        if not isinstance(value, str) or not value.strip():
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST, "params.value must be a non-empty model string"
            )
        state.runtime.agent_resolver.require_model_configured(value)
        return value
    if field == "temperature":
        try:
            return validate_temperature(value, label="params.value", allow_none=False)
        except SettingsValidationError as exc:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    if field == "top_p":
        try:
            return validate_top_p(value, label="params.value", allow_none=False)
        except SettingsValidationError as exc:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    if field == "compaction_policy":
        try:
            from core.settings.normalizers import normalize_compaction_policy

            return normalize_compaction_policy(value)
        except Exception as exc:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    if field == "tool_access":
        try:
            policy = normalize_tool_access(value)
        except ValueError as exc:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
        return policy.to_dict()
    if field == "tool_loading":
        try:
            return normalize_tool_loading(value)
        except ValueError as exc:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    if field == "project_memory_enabled":
        if not isinstance(value, bool):
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.value must be a boolean")
        return value
    if field == "permission_profile":
        return validate_profile_selection(state, value)
    if field == "permission_rules":
        try:
            return permission_rules_to_dict(normalize_permission_rules(value))
        except ValueError as exc:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, f"params.value: {exc}") from exc
    try:
        return validate_thinking_effort(value, label="params.value", allow_none=False)
    except SettingsValidationError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc


async def _remove_project(state: Any, params: JsonObject) -> JsonObject:
    """Archive a Project, or with ``permanent`` delete it right away.

    A permanent removal archives first, then purges that entry after the
    reference lock is released, so a long purge never holds it.
    """
    _reject_unsupported(
        params,
        rpc_request_fields("project.rm"),
        "project.rm",
    )

    project_id = _required_string(params, "project_id")
    copy_identity_files = _optional_bool(params, "copy_rooted_agent_identity_files", default=False)
    permanent = _optional_bool(params, "permanent", default=False)
    try:
        # The Agent delete lock serializes the reference check and the archive it
        # admits against every other Agent and Project lifecycle change.
        async with _projects(state).move_guard(project_id), _agent_reference_lock(state):
            try:
                outcome = await state.runtime.archive.archive_project(
                    project_id, copy_identity_files=copy_identity_files
                )
            except ArchiveSubjectInUseError as exc:
                raise RpcError(
                    RPC_ERROR_PROJECT_IN_USE,
                    f"cannot remove project referenced by {', '.join(exc.references)}",
                ) from exc
            except RunAdmissionBlockedError as exc:
                raise RpcError(
                    RPC_ERROR_PROJECT_BUSY,
                    "cannot remove project with active or queued runs",
                ) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    await publish_archived_sessions(state, outcome.review_addresses)
    publish_resource_changed(state, RESOURCE_KIND_AGENTS)
    publish_resource_changed(state, RESOURCE_KIND_PROJECTS)
    purge = (
        await purge_permanently(state, outcome.entry_id)
        if permanent
        else {"archive_entry_id": outcome.entry_id, **not_purged()}
    )
    return {
        "project_id": project_id,
        **purge,
        "session_count": outcome.session_count,
        "affected_agent_ids": list(outcome.affected_agent_ids),
        "copied_files": {agent_id: list(files) for agent_id, files in outcome.copied_files.items()},
        "backed_up_files": {
            agent_id: list(files) for agent_id, files in outcome.backed_up_files.items()
        },
    }


def _scan_preview(state: Any, project: Project) -> JsonObject:
    """Scan one project into the agent-facing Team + report preview."""
    resolver = _agent_resolver(state)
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


def _project_skill_pool(state: Any, project_id: str) -> JsonObject:
    """Return the project's skill pool for the whitelist editor.

    ``project`` is the project's own scanned skills (auto-on, off-exception list).
    ``global`` is the user's global home, the configured ``skill_directories`` and
    loaded Extension skills; ``bundled`` is the skills shipped with vBot — both
    opt-in lists, each with names a project skill shadows removed (project wins the
    collision). Policy-disabled skills are absent. All sorted by name. The
    classification is the Skill runtime's ``project_skill_pool``, shared with the
    Skill inventory.

    Each pool entry is a ``{"name", "description"}`` object so the whitelist editor's
    chips can show the skill's description on hover, matching the tool pool.

    Guarded with ``getattr`` so a minimal test runtime without the skill seam degrades
    to empty pools rather than raising.
    """
    project_skill_pool = getattr(state.runtime, "project_skill_pool", None)
    pool = project_skill_pool(project_id) if callable(project_skill_pool) else {}
    return {
        source: [
            {"name": skill.name, "description": getattr(skill, "description", "")}
            for skill in pool.get(source, [])
        ]
        for source in ("project", "bundled", "global")
    }


def _set_changes(params: JsonObject) -> JsonObject:
    changes: JsonObject = {}
    if "cwd" in params:
        changes["cwd"] = _required_string(params, "cwd")
    if "display_name" in params:
        display_name = params["display_name"]
        if display_name is not None and not isinstance(display_name, str):
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "params.display_name must be a string or null",
            )
        changes["display_name"] = display_name
    if "default_agent" in params:
        changes["default_agent"] = _optional_string(params, "default_agent") or ""
    if "default_model" in params:
        changes["default_model"] = _optional_string(params, "default_model") or ""
    # Not _optional_string: it rejects "", but "" is a real thinking value
    # ("provider default"). Presence decides change-vs-not; null clears the
    # default, "" forces the provider default, a level sets it.
    if "default_temperature" in params:
        changes["default_temperature"] = _validate_default_temperature(
            params["default_temperature"]
        )
    if "default_thinking_effort" in params:
        changes["default_thinking_effort"] = _validate_default_thinking_effort(
            params["default_thinking_effort"]
        )
    if "default_top_p" in params:
        changes["default_top_p"] = _validate_default_top_p(params["default_top_p"])
    if "sources" in params:
        changes["sources"] = _validated_sources(params["sources"])
    if "model_mappings" in params:
        changes["model_mappings"] = params["model_mappings"]
    if "auto_load" in params:
        changes["auto_load"] = _optional_auto_load(params)
    for switch in ("auto_instructions", "folder_instructions", "memory_enabled"):
        if switch in params:
            changes[switch] = _optional_bool(params, switch, default=True)
    if "context_commands" in params:
        try:
            changes["context_commands"] = normalize_context_commands(params["context_commands"])
        except ValueError as error:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, f"params.context_commands {error}") from error
    # The Skill Whitelist fields are lists of non-empty strings; an explicit empty
    # list is a real value, so presence in params — not truthiness — decides
    # whether the field changes.
    for list_field in (
        "skills_bundled_enabled",
        "skills_global_enabled",
        "skills_project_disabled",
    ):
        if list_field in params:
            changes[list_field] = _string_list_field(params, list_field)
    return changes


def _optional_auto_load(params: JsonObject) -> list[str]:
    value = params.get("auto_load")
    if value is None:
        return []
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.auto_load must be a list of non-empty strings",
        )
    return list(value)


def _string_list_field(params: JsonObject, key: str) -> list[str]:
    """Validate a list-of-non-empty-strings param (an empty list is allowed)."""
    value = params.get(key)
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.{key} must be a list of non-empty strings",
        )
    return list(value)


def _validate_default_temperature(value: Any) -> float | None:
    """Validate the optional project-default temperature (null allowed = no default).

    Delegates to the canonical ``core.settings`` rule (the single ``[0, 2]``
    authority), wrapping its error as ``invalid_request`` — exactly as the
    ``agent.*`` RPC validates the per-agent temperature (D5).
    """
    try:
        return validate_temperature(value, label="params.default_temperature", allow_none=True)
    except SettingsValidationError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc


def _validate_default_top_p(value: Any) -> float | None:
    """Validate the optional project-default top_p (null allowed = no default)."""
    try:
        return validate_top_p(value, label="params.default_top_p", allow_none=True)
    except SettingsValidationError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc


def _validate_default_thinking_effort(value: Any) -> str | None:
    """Validate the optional project-default thinking effort (null = no default).

    Delegates to the canonical ``core.settings`` rule, which accepts ``""`` as the
    explicit "provider default" value; wraps its error as ``invalid_request``.
    """
    try:
        return validate_thinking_effort(
            value, label="params.default_thinking_effort", allow_none=True
        )
    except SettingsValidationError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc


def _validated_sources(
    value: Any, *, root: Path | None = None, known: set[str] | None = None
) -> list[dict[str, Any]]:
    """Validate a Source list; with ``root``, also adopt its newly added Skill folders."""
    try:
        sources = normalize_sources(value)
        if root is not None:
            sources = adopt_folder_sources(root, sources, known=known or set())
        return [item.to_dict() for item in sources]
    except ValueError as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error


def _validated_model_mappings(state: Any, value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or any(
        not isinstance(key, str)
        or not key.strip()
        or not isinstance(model, str)
        or not model.strip()
        for key, model in value.items()
    ):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "model_mappings must map Model wishes to usable vBot Models"
        )
    for model in value.values():
        try:
            _agent_resolver(state).require_model_configured(model)
        except ValueError as error:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    return dict(value)


async def _detect_project(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("project.detect"), "project.detect")
    if "ssh_directory" in params:
        try:
            directory = SshDirectory.from_dict(params["ssh_directory"])
        except ValueError as error:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, f"SSH working directory: {error}") from error
        return await _repository_workers(directory.path, directory).run(
            _detect_ssh_sources, state, params
        )
    cwd = _optional_string(params, "cwd")
    if not cwd:
        return {"cwd_exists": False, "sources": []}
    return await _repository_workers(cwd, None).run(_detect_project_sources, cwd)


def _guard_ssh_selection(params: JsonObject) -> None:
    if "ssh_directory" in params:
        require_ssh_operator()
        raw = params["ssh_directory"]
        if not isinstance(raw, dict):
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "ssh_directory must be an object.")
        _reject_unsupported(raw, {"host", "path"}, "ssh_directory")
        if "cwd" in params:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "Choose either cwd or ssh_directory.")


def _checked_ssh_directory(params: JsonObject) -> SshDirectory | None:
    if "ssh_directory" not in params:
        return None
    try:
        return check_ssh_workdir(SshDirectory.from_dict(params["ssh_directory"]))
    except SshSetupError as error:
        raise ssh_setup_rpc_error(error) from error
    except (ValueError, OSError) as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"SSH working directory: {error}") from error


def _project_sources(
    state: Any,
    raw: Any,
    remote: SshDirectory | None,
    cwd: str,
    auto_load: list[str],
    known: set[str],
) -> list[dict[str, Any]]:
    selections = _validated_sources(raw)
    if remote is None:
        root = normalize_cwd(cwd)
    else:
        try:
            root = _projects(state).ssh_sources.root(
                remote, auto_load, normalize_sources(selections), refresh=True
            )
        except (OSError, ValueError) as error:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, f"SSH Project inputs: {error}") from error
    return _validated_sources(selections, root=root, known=known)


def _detect_ssh_sources(state: Any, params: JsonObject) -> JsonObject:
    remote = _checked_ssh_directory(params)
    assert remote is not None
    try:
        root = _projects(state).ssh_sources.root(remote, [], [], refresh=True)
        return {"cwd_exists": True, "sources": [item.to_dict() for item in detect_sources(root)]}
    except (ValueError, OSError) as error:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"SSH Project inputs: {error}") from error


def _detect_project_sources(cwd: str | None) -> JsonObject:
    if not cwd or not cwd_exists(cwd):
        return {"cwd_exists": False, "sources": []}
    return {"cwd_exists": True, "sources": [item.to_dict() for item in detect_sources(Path(cwd))]}


def _display_name_from_cwd(cwd: str) -> str:
    """Derive a display name from the repo folder basename when none is given."""
    name = Path(cwd).name
    return name or cwd


def _slug_from_display_name(display_name: str) -> str:
    try:
        slug = slugify_project_id(display_name)
    except ValueError as exc:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"cannot derive a project id from {display_name!r}: "
            "provide a display_name with letters or digits",
        ) from exc
    if is_reserved_name(slug):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            reserved_name_message(
                "Project id",
                slug,
                advice=(
                    f"provide a display_name other than {display_name!r}, "
                    "from which the Project id is derived"
                ),
            ),
        )
    return slug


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
        "skills_bundled_enabled": list(project.skills_bundled_enabled),
        "skills_global_enabled": list(project.skills_global_enabled),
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


def _add_owner(params: JsonObject) -> str:
    # Group concurrent requests for the same candidate without resolving a host
    # or changing which validation error its worker returns.
    name = params.get("display_name")
    if not isinstance(name, str) or not name.strip():
        remote = params.get("ssh_directory")
        if isinstance(remote, dict) and isinstance(remote.get("path"), str):
            name = PurePosixPath(remote["path"]).name or remote.get("host")
        else:
            cwd = params.get("cwd")
            name = _display_name_from_cwd(cwd) if isinstance(cwd, str) else None
    try:
        return slugify_project_id(name) if isinstance(name, str) else ""
    except ValueError:
        return ""


def _with_saved_view(
    handler: MutationHandler, *, adding: bool = False, team_override: bool = False
) -> MutationHandler:
    async def write(state: Any, params: JsonObject) -> JsonObject:
        owner = _add_owner(params) if adding else _required_string(params, "project_id")
        key = (asyncio.get_running_loop(), id(_projects(state)), owner)
        lock = _WRITE_LOCKS.setdefault(key, asyncio.Lock())
        async with lock:
            return await settle_before_cancelling(handler(state, params))

    # Settings and Agent-reference guards precede the Project write guard.
    commit = guard_profile_assignment(write, team_override=True) if team_override else write

    async def run(state: Any, params: JsonObject) -> JsonObject:
        saved = await commit(state, params)
        project = saved["project"]
        binding = (project.cwd, project.ssh_directory)
        store = _projects(state)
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

    return run


def _guard_project_access(handler: MutationHandler) -> MutationHandler:
    async def run(state: Any, params: JsonObject) -> JsonObject:
        _guard_ssh_selection(params)
        # A serialized mutation admits its work in a child task. Carry only the
        # source grant, bound at operator ingress, to the actual Project worker.
        with ssh_work_scope(ssh_work_allowed() and is_ssh_operator()):
            try:
                return await handler(state, params)
            except (SshError, SshProjectAccessError, PermissionError) as exc:
                raise _map_expected_error(exc) from exc

    return run


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return the project RPC handlers."""

    handlers: dict[str, MutationHandler] = {
        "project.add": _with_saved_view(_add_project, adding=True),
        "project.list": _list_projects,
        "project.show": _show_project,
        "project.set": _with_saved_view(_set_project),
        "project.set_override": _with_saved_view(_set_override, team_override=True),
        "project.clear_override": _with_saved_view(_clear_override, team_override=True),
        "project.rm": _remove_project,
        "project.reorder": serialized_mutation(
            _reorder_projects, lock_attribute="_project_order_lock"
        ),
        "project.detect": _detect_project,
    }
    return {name: _guard_project_access(handler) for name, handler in handlers.items()}
