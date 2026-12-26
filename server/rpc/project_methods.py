"""Project RPC handlers: ``project.add/list/show/set/rm/reorder`` plus the scan preview.

A Project is a first-class backend entity (see GLOSSARY → Project): a stable
``project_id`` slug, a changeable display name, a repo ``cwd``, optional
project-default agent/model pointers, an ``auto_load`` file list, and a Team
scanned live from the repo. These handlers are the agent-facing surface over the
:class:`core.projects.ProjectStore` anchor lifecycle and the
:class:`core.projects.AgentResolver` scan preview.

Addressing is Option 1 (plan requirement): the ``project_id`` is an explicit
param, never an ``agent@project`` string parsed here. The ``agent@project`` outer
spelling belongs to the session/chat RPC entry, not to this module.

**Remove lock.** ``project.rm`` moves the anchor and the Project's Sessions into
an archive entry (never the repo) unless the Project is in use: an atomic Run
Admission Guard covers Project-anchored work and Identity Sessions working in the
Project (``RPC_ERROR_PROJECT_BUSY``), while the Agent-reference lock covers
automation references and default-Project updates (``RPC_ERROR_PROJECT_IN_USE``).
"""

from __future__ import annotations

import asyncio
from pathlib import Path, PurePosixPath
from typing import Any
from weakref import WeakValueDictionary

from core.archive import ArchiveSubjectInUseError
from core.computers.ssh import SshError
from core.projects import (
    Project,
    slugify_project_id,
)
from core.projects.projects import (
    SshProjectAccessError,
    validate_ssh_project_inputs,
)
from core.runs import RunAdmissionBlockedError
from core.settings import (
    SettingsValidationError,
    validate_temperature,
    validate_thinking_effort,
    validate_top_p,
)
from core.utils.context_commands import NEW_PROJECT_CONTEXT_COMMANDS, normalize_context_commands
from core.utils.ids import is_reserved_name, reserved_name_message
from core.utils.logging import get_logger
from core.utils.ssh_authority import (
    ssh_work_allowed,
    ssh_work_scope,
)
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools, settle_before_cancelling
from server.events import RESOURCE_KIND_AGENTS, RESOURCE_KIND_PROJECTS, RESOURCE_KIND_SKILLS
from server.rpc._mutations import MutationHandler, serialized_mutation
from server.rpc._permission_profiles import guard_profile_assignment
from server.rpc._project_overrides import (
    _clear_override_record,
    _set_override_record,
)
from server.rpc._project_reads import (
    _list_projects,
    _ordered_projects_payload,
    _saved_project_projection,
    _show_project,
)
from server.rpc._project_sources import (
    _checked_ssh_directory,
    _detect_project,
    _guard_ssh_selection,
    _project_sources,
    _required_local_cwd,
    _validated_sources,
)
from server.rpc._session_execution import is_ssh_operator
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
    _required_order_revision,
    _required_string,
    _validate_string_list,
    rpc_request_fields,
)

JsonObject = dict[str, Any]
_LOGGER = get_logger("server.rpc.projects")
_PROJECT_ORDER = BoundedWorkerPool(name="project-order", max_workers=1, daemon=True)
_PROJECT_WRITES = OwnerWorkerPools[str](name="project-write", max_workers=1)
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
        "skills_project_disabled",
    }
)


def _invalidate_project_caches(state: Any, project_id: str) -> None:
    """Drop discovery and Skill projections derived from a Project.

    Team membership depends on cwd and source format. SkillRuntime also embeds
    Project grants and labels in Identity registries. Refresh both after material
    Project edits so callers need not mirror either owner's cache dependencies.
    """
    state.runtime.agent_resolver.invalidate_team_cache(project_id)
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


# A bare cwd is a valid Project (GLOSSARY → Project; a minimal Project is
# just a cwd): the chosen format location's presence is surfaced in the scan
# preview's Team, never a hard add-time requirement, so add only validates that
# the folder exists and is not already claimed. Sources are detected from the
# repository unless an explicit ordered selection is supplied.
def _add_project_record(state: Any, params: JsonObject) -> Project:
    """Validate and create one Project on a worker thread."""
    _reject_unsupported(params, rpc_request_fields("project.add"), "project.add")

    remote = _checked_ssh_directory(params)
    location = remote.path if remote else _required_string(params, "cwd")
    cwd = location if remote else _required_local_cwd(location)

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
    skill_lists = (
        {"skills_project_disabled": _string_list_field(params, "skills_project_disabled")}
        if "skills_project_disabled" in params
        else {}
    )
    resolved_display_name = display_name or (
        PurePosixPath(cwd).name or remote.host
        if remote
        else _display_name_from_cwd(location, resolved=cwd)
    )
    project_id = _slug_from_display_name(resolved_display_name)

    try:
        if remote is not None:
            validate_ssh_project_inputs(auto_load, sources or [])
        project: Project = state.runtime.projects.create(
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


async def _reorder_projects(state: Any, params: JsonObject) -> JsonObject:
    """Store the user's Project order: every registered Project id, in the new order.

    ``expected_revision`` is the ``order_revision`` the caller last read; a
    changed list or order refuses with ``project_order_conflict``. Answers like
    ``project.list`` without scans.
    """
    _reject_unsupported(params, rpc_request_fields("project.reorder"), "project.reorder")
    project_ids = _validate_string_list("project_ids", params.get("project_ids"))
    expected_revision = _required_order_revision(params)
    try:
        listing = await _PROJECT_ORDER.run(
            state.runtime.projects.reorder, project_ids, expected_revision=expected_revision
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if listing.order_changed:
        publish_resource_changed(state, RESOURCE_KIND_PROJECTS)
        _LOGGER.debug("Project order updated (projects=%s)", ",".join(project_ids))
    return await _ordered_projects_payload(state, listing, False)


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

    try:
        current_project = state.runtime.projects.get(project_id)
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
        project = state.runtime.projects.update(project_id, **changes)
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


async def _clear_override(state: Any, params: JsonObject) -> JsonObject:
    project_id = _required_string(params, "project_id")
    project, changed = await _PROJECT_WRITES.for_owner(project_id).run(
        _clear_override_record, state, params
    )
    if changed:
        _publish_override_change(state)
    return {"project": project}


def _publish_override_change(state: Any) -> None:
    """Invalidate the Project and its Team member's effective configuration.

    An override is the winning tier of the member's Model, Tool and Permission
    Rules resolution, so accessors showing that Agent (the Chat composer's
    Restricted badge among them) read it again.
    """
    publish_resource_changed(state, RESOURCE_KIND_PROJECTS)
    publish_resource_changed(state, RESOURCE_KIND_AGENTS)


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
        async with state.runtime.projects.move_guard(project_id), _agent_reference_lock(state):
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


def _set_changes(params: JsonObject) -> JsonObject:
    changes: JsonObject = {}
    if "cwd" in params:
        changes["cwd"] = _required_local_cwd(_required_string(params, "cwd"))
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
    # An explicit empty list is a real value, so presence in params — not
    # truthiness — decides whether the field changes.
    if "skills_project_disabled" in params:
        changes["skills_project_disabled"] = _string_list_field(params, "skills_project_disabled")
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

    Delegates to the canonical ``core.settings`` rule and wraps its error as
    ``invalid_request``.
    """
    try:
        return validate_thinking_effort(
            value, label="params.default_thinking_effort", allow_none=True
        )
    except SettingsValidationError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc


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
            state.runtime.agent_resolver.require_model_configured(model)
        except ValueError as error:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
    return dict(value)


def _display_name_from_cwd(cwd: str, *, resolved: str | None = None) -> str:
    """Keep a chosen folder's name, including aliases. Only the worker resolves shortcuts."""
    location = Path(cwd.strip())
    if resolved and (location in (Path("~"), Path(".")) or location.name == ".."):
        location = Path(resolved)
    return location.name or cwd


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
        key = (asyncio.get_running_loop(), id(state.runtime.projects), owner)
        lock = _WRITE_LOCKS.setdefault(key, asyncio.Lock())
        async with lock:
            return await settle_before_cancelling(handler(state, params))

    # Settings and Agent-reference guards precede the Project write guard.
    commit = guard_profile_assignment(write, team_override=True) if team_override else write

    async def run(state: Any, params: JsonObject) -> JsonObject:
        saved = await commit(state, params)
        return await _saved_project_projection(state, saved["project"])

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
