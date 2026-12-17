"""Agent methods.

Agent store operations read or write Sessions: reads verify an Identity Agent's
current-Session pointer, and create, rename and delete create, retarget or
archive its Sessions. Each operation therefore runs as one unit on the Session
database's worker pool (``ChatSessionManager.run_async``); publication stays on
the Event Loop.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import replace
from typing import Any

from core.agents import AgentPlacement, AgentStore, SoulFile
from core.archive import ArchiveSubjectInUseError
from core.memory import MEMORY_PROMPT_MODES
from core.permissions import (
    PermissionRulesError,
    normalize_permission_rules,
    permission_rules_to_dict,
)
from core.projects import ProjectNotFoundError
from core.prompts import INLINE_FILE_MAX_BYTES, load_bundled_default_layout
from core.runs import RunAdmissionBlockedError
from core.runtime._new_tools import apply_new_tools, new_tools_offer
from core.settings import (
    ALLOWED_THINKING_EFFORTS,
    MAX_TEMPERATURE,
    MIN_TEMPERATURE,
    SettingsValidationError,
    is_valid_agent_id,
    validate_temperature,
    validate_thinking_effort,
    validate_top_p,
)
from core.tools.availability import (
    BASH_ALLOWED_ENV_KEY,
    BASH_TOOL_SETTINGS_KEY,
    normalize_env_keys,
    normalize_tool_access,
)
from core.tools.tool_loading import normalize_tool_loading
from core.utils.context_commands import normalize_context_commands
from core.utils.logging import get_logger
from server.access import ACCESS_DENIED, current_principal
from server.events import (
    RESOURCE_KIND_AGENTS,
    RESOURCE_KIND_CHANNELS,
    RESOURCE_KIND_CRON,
    RESOURCE_KIND_NEW_TOOLS,
    RESOURCE_KIND_SESSIONS,
)
from server.rpc._permission_profiles import (
    check_reviewed_rules,
    guard_profile_assignment,
    inline_profile_precondition,
    validate_profile_selection,
)
from server.rpc.agent_refs import (
    _agent_reference_lock,
    _guard_agent_lifecycle,
    _subagents_reference_identity_agent,
    agent_profile_guard,
)
from server.rpc.archive_methods import not_purged, purge_permanently
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import (
    RPC_ERROR_AGENT_BUSY,
    RPC_ERROR_AGENT_IN_USE,
    RPC_ERROR_INVALID_REQUEST,
    RPC_ERROR_LAST_AGENT,
    RpcError,
)
from server.rpc.event_bridge import publish_archived_sessions, publish_resource_changed
from server.rpc.payloads import AgentResponseDefaults, _agent_response
from server.rpc.setup_methods import observe_configuration
from server.rpc.validation import (
    _ensure_model_connection_supported,
    _optional_bool,
    _reject_unsupported,
    _required_string,
    _validate_string_list,
    rpc_request_fields,
)

JsonObject = dict[str, Any]

_LOGGER = get_logger("server.rpc.agents")

__all__ = ["ALLOWED_THINKING_EFFORTS", "MAX_TEMPERATURE", "MIN_TEMPERATURE"]


async def _list_agents(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("agent.list"), "agent.list")
    compact = _optional_bool(params, "compact", default=False)

    def read() -> JsonObject:
        # Agent reads load agent.json and may repair a current Session pointer.
        roster = state.runtime.agents.personal_roster()
        result = _agent_list_response(state, roster, compact=compact)
        if not roster.complete:
            # Editors must not interpret an unreadable Agent as a removal.
            result["complete"] = False
        return result

    return await _run_agent_operation(state, read)


async def _reorder_agents(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("agent.reorder"), "agent.reorder")
    agent_ids = _validate_string_list("agent_ids", params.get("agent_ids"))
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
        async with _agent_reference_lock(state):
            # The roster read verifies every current-Session pointer.
            listing = await state.runtime.chat_sessions.run_async(
                state.runtime.agents.reorder,
                agent_ids,
                expected_revision=expected_revision,
            )
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    if listing.order_changed:
        publish_resource_changed(state, RESOURCE_KIND_AGENTS)
        _LOGGER.debug("Agent order updated (agents=%s)", ",".join(agent_ids))
    return await _run_agent_operation(state, _agent_list_response, state, listing)


def _agent_list_response(state: Any, listing: Any, *, compact: bool = False) -> JsonObject:
    """Blocking: an Agent payload resolves its Model's Connection."""
    defaults = AgentResponseDefaults.read(state) if listing.agents else None
    inherited = defaults.inherited_payload() if compact and defaults is not None else None
    rows = []
    for agent in listing.agents:
        # The roster read holds each Agent's persisted values: no file is read again.
        row = _agent_response(
            state,
            agent,
            listing.persisted[agent.id],
            placement=listing.placements[agent.id],
            defaults=defaults,
            include_shared_defaults=not compact,
        )
        if inherited is not None:
            row = {field: value for field, value in row.items() if value is not None}
            config = row["config"]
            row["config"] = {field: value for field, value in config.items() if value is not None}
            if not row["custom_system_prompt_enabled"]:
                del row["custom_system_prompt_enabled"]
        rows.append(row)
    result: JsonObject = {"agents": rows, "order_revision": listing.order_revision}
    if inherited is not None:
        result["defaults"] = inherited
    return result


async def _get_agent(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("agent.get"), "agent.get")

    agent_id = _required_string(params, "id")

    def read() -> JsonObject:
        return _agent_response(state, state.runtime.agents.get(agent_id))

    return await _run_agent_operation(state, read, profile=params)


async def _suggest_agent_description(state: Any, params: JsonObject) -> JsonObject:
    """Draft a description of an Identity Agent with its own Model; nothing is saved."""
    _reject_unsupported(
        params, rpc_request_fields("agent.suggest_description"), "agent.suggest_description"
    )
    agent_id = _required_string(params, "id")
    try:
        expected = (
            _required_string(params, "expected_incarnation")
            if "expected_incarnation" in params
            else None
        )
        description = await state.runtime.suggest_agent_description(
            agent_id, expected_incarnation=expected
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {"description": description}


def _soul_response(soul: SoulFile) -> JsonObject:
    return {
        "content": soul.content,
        "revision": soul.revision,
        "path": soul.path,
        # Larger files reach no System Prompt (``render_prompt_file``).
        "prompt_limit_bytes": INLINE_FILE_MAX_BYTES,
    }


async def _get_agent_soul(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("agent.soul.get"), "agent.soul.get")
    agent_id = _required_string(params, "id")

    agents: AgentStore = state.runtime.agents

    def read() -> JsonObject:
        # A newly opened editor binds to the Agent that owns these exact bytes.
        with agents.lifecycle_guard():
            incarnation = agents.capture_creation_identity(agent_id)
            return {**_soul_response(agents.read_soul(agent_id)), "incarnation": incarnation}

    return await _run_agent_operation(state, read, profile=params)


async def _set_agent_soul(state: Any, params: JsonObject) -> JsonObject:
    """Replace SOUL.md at ``revision``; ``soul_conflict`` carries the current file."""
    _reject_unsupported(params, rpc_request_fields("agent.soul.set"), "agent.soul.set")
    agent_id = _required_string(params, "id")
    content = params.get("content")
    if not isinstance(content, str):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "content must be a string")
    revision = params.get("revision")
    if not isinstance(revision, str):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "revision must be a string")

    agents: AgentStore = state.runtime.agents

    soul = await _run_agent_operation(
        state,
        lambda: agents.write_soul(agent_id, content, expected_revision=revision),
        profile=params,
    )
    # Open editors in other windows re-read the Agent and its SOUL preview.
    publish_resource_changed(state, RESOURCE_KIND_AGENTS)
    _LOGGER.info("Agent SOUL.md updated (agent=%s)", agent_id)
    return _soul_response(soul)


def _create_agent_record(state: Any, params: JsonObject) -> JsonObject:
    agent_id = _required_string(params, "id")
    try:
        changes = _agent_changes(
            state, params, blocked={"id", "expected_profile_rules"}, for_create=True
        )
        if "expected_profile_rules" in params:
            selected = changes.get("permission_profile")
            if selected is None:
                raise RpcError(
                    RPC_ERROR_INVALID_REQUEST,
                    "A reviewed Agent creation needs a permission profile.",
                )
            rules = state.runtime.agent_resolver.permission_rules_for_profile(selected)
            check_reviewed_rules(params, {"value": permission_rules_to_dict(rules)})
        name = changes.pop("name", None)
        _ensure_agent_model_connections(state, changes)
        state.runtime.agents.create(agent_id, name, **changes)
        if changes.get("custom_system_prompt_enabled") is True:
            _seed_agent_custom_prompt(state, agent_id)
        agent = state.runtime.agents.get(agent_id)
        observe_configuration(state)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return _agent_response(state, agent)


def _update_agent_record(state: Any, params: JsonObject) -> tuple[JsonObject, list[str]]:
    agent_id = _required_string(params, "id")
    try:
        changes = _agent_changes(
            state,
            params,
            blocked={
                "id",
                "expected_incarnation",
                "require_no_permission_profile",
                "expected_profile_rules",
            },
            for_create=False,
        )
        unbound = inline_profile_precondition(
            params,
            inline_rules="permission_rules" in changes and "permission_profile" not in changes,
        )
        if "expected_profile_rules" in params:
            raw = state.runtime.agents.get_raw(agent_id)
            profile = changes.get("permission_profile", raw.permission_profile)
            inline = changes.get("permission_rules", raw.permission_rules)
            if changes.get("permission_profile") is not None:
                inline = None
            elif changes.get("permission_rules") is not None:
                profile = None
            proposed = replace(raw, permission_rules=inline, permission_profile=profile)
            effective = state.runtime.agent_resolver.effective_config_for_identity(proposed)
            check_reviewed_rules(params, effective["permission_rules"])
        copy_workspace_identity_files = changes.pop("copy_workspace_identity_files", False)
        root_project_id = changes.get("root_project_id")
        if root_project_id is not None:
            try:
                state.runtime.projects.get(root_project_id)
            except ProjectNotFoundError as exc:
                raise RpcError(
                    RPC_ERROR_INVALID_REQUEST, f"unknown Project: {root_project_id}"
                ) from exc
        _ensure_agent_model_connections(state, changes)
        start_fields = {"model", "thinking_effort"}.intersection(changes)
        if start_fields:
            raw_agent = state.runtime.agents.get_raw(agent_id)
            if any(changes[field] != getattr(raw_agent, field) for field in start_fields):
                state.runtime.agent_resolver.preserve_agent_sessions(None, agent_id)
        if {"permission_profile", "permission_rules"}.intersection(changes):
            raw_agent = state.runtime.agents.get_raw(agent_id)
            state.runtime.agent_resolver.preserve_agent_access(
                None, agent_id, raw_agent.permission_profile
            )
        previous_agent = state.runtime.agents.get(agent_id)
        observe_configuration(state)
        if (
            changes.get("custom_system_prompt_enabled") is True
            and not previous_agent.custom_system_prompt_enabled
        ):
            _seed_agent_custom_prompt(state, agent_id)
        update_result = state.runtime.agents.update_with_metadata(
            agent_id,
            copy_workspace_identity_files=copy_workspace_identity_files,
            require_no_permission_profile=unbound,
            **changes,
        )
        agent = update_result.agent
        observe_configuration(state)
        changed_field_names = {"tools" if field == "subagent_allow" else field for field in changes}
        changed_fields = sorted(
            field
            for field in changed_field_names
            if getattr(previous_agent, field, None) != getattr(agent, field, None)
        )
        if update_result.copied_files or update_result.backed_up_files:
            changed_fields.append("workspace_identity_files")
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    response = _agent_response(state, agent)
    response["workspace_relocation"] = {
        "copied_files": list(update_result.copied_files),
        "backed_up_files": list(update_result.backed_up_files),
        "backup_created": update_result.backup_dir is not None,
    }
    return response, changed_fields


async def _run_agent_operation[Result](
    state: Any, operation: Callable[..., Result], *arguments: Any, profile: JsonObject | None = None
) -> Result:
    """Run one Agent operation on the Session pool, optionally bound to an opened profile."""

    def run() -> Result:
        if profile is None or "expected_incarnation" not in profile:
            return operation(*arguments)
        with agent_profile_guard(state.runtime.agents, _required_string(profile, "id"), profile):
            return operation(*arguments)

    try:
        result: Result = await state.runtime.chat_sessions.run_async(run)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return result


@_guard_agent_lifecycle
async def _create_agent(state: Any, params: JsonObject) -> JsonObject:
    # Agent and Session files are written on a worker; publication stays on the loop.
    response = await _run_agent_operation(state, _create_agent_record, state, params)
    # Agent CRUD rides the generic reload-on-change channel ("one app system"):
    # the signal carries no agent data, open windows re-fetch agent.list.
    publish_resource_changed(state, RESOURCE_KIND_AGENTS)
    _LOGGER.info("Agent created (agent=%s)", response["id"])
    return response


@_guard_agent_lifecycle
async def _update_agent(state: Any, params: JsonObject) -> JsonObject:
    def update() -> tuple[JsonObject, list[str]]:
        if params.get("root_project_id") is None:
            return _update_agent_record(state, params)
        # The same cross-store lock order as a Skill merge: Agent first, then Project.
        with state.runtime.agents.lifecycle_guard(), state.runtime.projects.configuration_guard():
            return _update_agent_record(state, params)

    response, changed_fields = await _run_agent_operation(state, update, profile=params)
    publish_resource_changed(state, RESOURCE_KIND_AGENTS)
    if changed_fields:
        _LOGGER.info(
            "Agent updated (agent=%s fields=%s)",
            response["id"],
            ",".join(changed_fields),
        )
    return response


async def _apply_access_defaults(state: Any, params: JsonObject) -> JsonObject:
    """Stamp Tool access and/or Skills onto selected personal Identity Agents."""
    if current_principal() is None:
        raise RpcError(
            ACCESS_DENIED,
            "Applying shared Tool and Skill defaults requires a request from a signed-in client",
        )
    return await _apply_access_defaults_guarded(state, params)


@_guard_agent_lifecycle
async def _apply_access_defaults_guarded(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params,
        frozenset({"agent_ids", "tool_access", "allowed_skills"}),
        "agent.apply_access_defaults",
    )
    agent_ids = _validate_string_list("agent_ids", params.get("agent_ids"))
    if not agent_ids:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.agent_ids must not be empty")
    tool_access = (
        _validate_agent_field(state, "tool_access", params["tool_access"])
        if "tool_access" in params
        else None
    )
    allowed_skills = (
        _validate_agent_field(state, "allowed_skills", params["allowed_skills"])
        if "allowed_skills" in params
        else None
    )

    def apply() -> tuple[list[str], list[str]]:
        updated_ids, unchanged_ids, _ = state.runtime.agents.apply_access_defaults(
            agent_ids,
            tool_access=tool_access,
            allowed_skills=allowed_skills,
        )
        return updated_ids, unchanged_ids

    updated_ids, unchanged_ids = await _run_agent_operation(state, apply)
    if updated_ids:
        publish_resource_changed(state, RESOURCE_KIND_AGENTS)
        _LOGGER.info(
            "Applied Tool and Skill defaults to %d Agent(s) (agents=%s)",
            len(updated_ids),
            ",".join(updated_ids),
        )
    return {"updated": updated_ids, "unchanged": unchanged_ids}


async def _new_tools(state: Any, params: JsonObject) -> JsonObject:
    """Return the Tools not offered yet and the Agents the user can give them to."""
    _reject_unsupported(params, frozenset(), "agent.new_tools")

    def read() -> JsonObject:
        tools, agents = new_tools_offer(state.runtime)
        return {
            "tools": [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "family_label": getattr(tool, "family_label", None),
                    "extension": getattr(tool, "extension", None),
                }
                for tool in tools
            ],
            "agents": agents,
        }

    return await _run_agent_operation(state, read)


async def _apply_new_tools(state: Any, params: JsonObject) -> JsonObject:
    """Give the new Tools to exactly the chosen Agents and mark them offered."""
    if current_principal() is None:
        raise RpcError(
            ACCESS_DENIED, "Deciding about new Tools requires a request from a signed-in client"
        )
    return await _apply_new_tools_guarded(state, params)


@_guard_agent_lifecycle
async def _apply_new_tools_guarded(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params, frozenset({"tools", "agent_ids", "acknowledge_only"}), "agent.apply_new_tools"
    )
    tools = _validate_string_list("tools", params.get("tools"))
    if not tools:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.tools must not be empty")
    acknowledge_only = _optional_bool(params, "acknowledge_only", default=False)
    if acknowledge_only and "agent_ids" in params:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Omit agent_ids when only acknowledging Tools")
    agent_ids = (
        None
        if acknowledge_only
        else _validate_string_list("agent_ids", params.get("agent_ids", []))
    )
    try:
        updated_ids, changed = await _run_agent_operation(
            state, apply_new_tools, state.runtime, tools, agent_ids
        )
    except RpcError:
        # Some policies may already be durable before another policy or the
        # acknowledgement fails. Readers must see them even if a retry is a no-op.
        if not acknowledge_only:
            publish_resource_changed(state, RESOURCE_KIND_AGENTS)
        raise
    if updated_ids:
        publish_resource_changed(state, RESOURCE_KIND_AGENTS)
    if changed:
        publish_resource_changed(state, RESOURCE_KIND_NEW_TOOLS)
    return {"updated": updated_ids}


@_guard_agent_lifecycle
async def _rename_agent(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("agent.rename"), "agent.rename")
    agent_id = _required_string(params, "id")
    new_agent_id = _required_string(params, "new_id")
    if agent_id == new_agent_id:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.new_id must differ from params.id",
        )

    try:
        try:
            async with AsyncExitStack() as guards:
                for guarded_agent_id in sorted((agent_id, new_agent_id)):
                    await guards.enter_async_context(
                        state.chat_runs.agent_admission_guard(
                            guarded_agent_id,
                            project_id=None,
                        )
                    )
                busy_subagent_ids = [
                    guarded_agent_id
                    for guarded_agent_id in sorted((agent_id, new_agent_id))
                    if _subagents_reference_identity_agent(state, guarded_agent_id)
                ]
                if busy_subagent_ids:
                    raise RpcError(
                        RPC_ERROR_AGENT_BUSY,
                        (
                            "cannot rename agent while the old or new id has open "
                            f"Sub-Agent activity: {', '.join(busy_subagent_ids)}"
                        ),
                    )
                result = await state.runtime.rename_agent(agent_id, new_agent_id)
        except RunAdmissionBlockedError as exc:
            raise RpcError(
                RPC_ERROR_AGENT_BUSY,
                (
                    "cannot rename agent while the old or new id has active "
                    f"or queued runs: {agent_id} -> {new_agent_id}"
                ),
            ) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    response = await _run_agent_operation(state, _agent_response, state, result.agent)
    response["rename"] = {
        "old_id": agent_id,
        "new_id": new_agent_id,
        "channels_updated": list(result.channel_ids),
        "automations_updated": list(result.automation_ids),
        "agent_policies_updated": list(result.policy_agent_ids),
        "session_links_updated": result.session_link_count,
    }
    rename_scope = {"old_agent_id": agent_id, "new_agent_id": new_agent_id}
    publish_resource_changed(state, RESOURCE_KIND_AGENTS, scope=rename_scope)
    publish_resource_changed(state, RESOURCE_KIND_SESSIONS, scope=rename_scope)
    if result.channel_ids:
        publish_resource_changed(state, RESOURCE_KIND_CHANNELS)
    if result.automation_ids:
        publish_resource_changed(state, RESOURCE_KIND_CRON)
    return response


def _seed_agent_custom_prompt(state: Any, agent_id: str) -> None:
    """Seed an agent's prompt scope when its custom System Prompt is just enabled.

    Both halves of the System Prompt move into the agent's scope together (D4):
    the editable text fragments and the block layout, each seeded from the current
    effective default scope and independent afterwards. The effective default
    layout is the saved default-scope layout, falling back to the bundled default
    when the default scope owns none. Both seeds preserve an existing agent file,
    so re-enabling never clobbers an already-customized agent scope; text overrides
    are intentionally not copied — the agent inherits block text until it overrides.
    """

    storage = state.runtime.storage
    storage.copy_agent_prompt_fragments(agent_id)
    default_layout = storage.read_block_layout(None) or load_bundled_default_layout()
    storage.seed_agent_block_layout(agent_id, default_layout)


async def _delete_agent(state: Any, params: JsonObject) -> JsonObject:
    """Archive an Identity Agent, or with ``permanent`` delete it right away.

    A permanent delete archives first, so one transactional path removes the
    live Agent, then purges that entry outside the lifecycle guard: a long purge
    must not hold the reference lock other mutations wait for.
    """
    _reject_unsupported(params, rpc_request_fields("agent.delete"), "agent.delete")
    _required_string(params, "id")
    permanent = _optional_bool(params, "permanent", default=False)
    result = await _archive_agent(state, params)
    if not permanent:
        return {**result, **not_purged()}
    return {**result, **await purge_permanently(state, result["archive_entry_id"])}


@_guard_agent_lifecycle
async def _archive_agent(state: Any, params: JsonObject) -> JsonObject:
    agent_id = _required_string(params, "id")
    try:
        chat_sessions = state.runtime.chat_sessions
        personal = await _run_agent_operation(
            state, state.runtime.agents.personal_roster, profile=params
        )
        agents = personal.agents
        candidate = next((agent for agent in agents if agent.id == agent_id), None)
        if (
            candidate is not None
            and candidate.placement is None
            and not any(agent.id != agent_id and agent.placement is None for agent in agents)
        ):
            raise RpcError(RPC_ERROR_LAST_AGENT, "cannot delete the last agent in chat")
        try:
            # Identity scope only: a same-named Project Team agent remains
            # independent. The archive owns the Run guard and the reference check.
            outcome = await state.runtime.archive.archive_agent(agent_id)
        except ArchiveSubjectInUseError as exc:
            raise RpcError(
                RPC_ERROR_AGENT_IN_USE,
                f"cannot delete agent referenced by {', '.join(exc.references)}: {exc.subject_id}",
                data={"agent_id": exc.subject_id},
            ) from exc
        except RunAdmissionBlockedError as exc:
            blocked_id = getattr(exc, "agent_id", agent_id)
            raise RpcError(
                RPC_ERROR_AGENT_BUSY,
                f"cannot delete agent with active or queued runs: {blocked_id}",
                data={"agent_id": blocked_id},
            ) from exc
        # Read after the archive: it removed the Agent from their delegation lists.
        roster = await chat_sessions.run_async(state.runtime.agents.personal_roster)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    remaining = await _run_agent_operation(state, _agent_list_response, state, roster)
    result = {
        "agent_id": agent_id,
        "remaining_agents": remaining["agents"],
        "archive_entry_id": outcome.entry_id,
        "session_count": outcome.session_count,
        "external_workspace": outcome.external_workspace,
        "private_agent_ids": list(outcome.private_agent_ids),
    }
    await publish_archived_sessions(state, outcome.review_addresses)
    publish_resource_changed(state, RESOURCE_KIND_AGENTS)
    return result


def _agent_changes(
    state: Any, params: JsonObject, *, blocked: set[str], for_create: bool
) -> JsonObject:
    method = "agent.create" if for_create else "agent.update"
    public_fields = rpc_request_fields(method) - blocked

    if "subagent_allow" in params and "tools" in params:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "subagent_allow changes only the delegation allow-list; "
            "send it without tools, which replaces all Tool settings. Nothing was changed.",
        )

    if params.get("permission_rules") is not None and params.get("permission_profile") is not None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Choose permission_profile or permission_rules.")

    rejected_fields = sorted(set(params) - public_fields - blocked)
    if rejected_fields:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"unsupported agent fields: {', '.join(rejected_fields)}",
        )

    changes: JsonObject = {}
    for key, value in params.items():
        if key in blocked:
            continue
        changes[key] = _validate_agent_field(state, key, value)
    return changes


def _ensure_agent_model_connections(state: Any, changes: JsonObject) -> None:
    """Reject agent model / fallback_models pinned to a connection they forbid."""
    models = state.runtime.models
    model_binding = changes.get("model")
    if isinstance(model_binding, str):
        _ensure_model_connection_supported(models, "model", model_binding)
    fallback_models = changes.get("fallback_models")
    if isinstance(fallback_models, list):
        for index, binding in enumerate(fallback_models):
            if isinstance(binding, str):
                _ensure_model_connection_supported(
                    models,
                    f"fallback_models[{index}]",
                    binding,
                )


def _validate_agent_field(state: Any, key: str, value: Any) -> Any:
    if key == "placement":
        if isinstance(value, dict):
            kind = value.get("kind")
            if kind == "chat" and set(value) == {"kind"}:
                return None
            if kind == "helper" and set(value) == {"kind"}:
                return AgentPlacement("helper")
            if (
                kind == "private"
                and set(value) == {"kind", "owner_id"}
                and isinstance(value["owner_id"], str)
                and is_valid_agent_id(value["owner_id"])
            ):
                return AgentPlacement("private", value["owner_id"])
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.placement must be chat, helper, or private with owner_id",
        )
    if key == "subagent_allow":
        return _validate_string_list(key, value)
    if key in ("name", "description"):
        if value is not None and not isinstance(value, str):
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                f"params.{key} must be a string or null",
            )
        return value
    if key == "workspace":
        if value is not None and not isinstance(value, str):
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "params.workspace must be a string or null",
            )
        return value
    if key == "current_session_id":
        # ``null`` clears the pointer: the Agent opens a new conversation.
        if value is None:
            return ""
        if not isinstance(value, str) or not value:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST, f"params.{key} must be a non-empty string or null"
            )
        return value
    if key == "root_project_id":
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "params.root_project_id must be null or a non-empty string",
            )
        return value
    if key == "copy_workspace_identity_files":
        if not isinstance(value, bool):
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "params.copy_workspace_identity_files must be a boolean",
            )
        return value
    if key in {"model", "fallback_models"}:
        if key == "fallback_models":
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                raise RpcError(
                    RPC_ERROR_INVALID_REQUEST,
                    f"params.{key} must be a list of strings",
                )
            return value
        if not isinstance(value, str):
            raise RpcError(RPC_ERROR_INVALID_REQUEST, f"params.{key} must be a string")
        return value
    if key == "temperature":
        return _validate_temperature(value, allow_none=True)
    if key == "top_p":
        try:
            return validate_top_p(value, label="params.top_p", allow_none=True)
        except SettingsValidationError as exc:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    if key == "thinking_effort":
        return _validate_thinking_effort(value, allow_none=True)
    if key == "memory_prompt_mode":
        return _validate_memory_prompt_mode(value)
    if key == "tool_access":
        if value is None:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.tool_access must be an object")
        try:
            return normalize_tool_access(value)
        except ValueError as exc:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    if key == "allowed_skills":
        return _validate_string_list(key, value)
    if key == "excluded_skills":
        names = _validate_string_list(key, value)
        if any(not name.strip() for name in names):
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "params.excluded_skills must be a list of non-empty strings",
            )
        if "*" in names:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                'params.excluded_skills cannot contain "*"; '
                "set allowed_skills to [] to allow no Skills",
            )
        return names
    if key == "context_commands":
        try:
            return normalize_context_commands(value)
        except ValueError as error:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, f"params.{key} {error}") from error
    if key == "tools":
        if not isinstance(value, dict):
            raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.tools must be an object")
        bash = value.get(BASH_TOOL_SETTINGS_KEY)
        if bash is not None and not isinstance(bash, dict):
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                f"params.tools.{BASH_TOOL_SETTINGS_KEY} must be an object",
            )
        if isinstance(bash, dict):
            unsupported_bash = sorted(set(bash) - {BASH_ALLOWED_ENV_KEY})
            if unsupported_bash:
                raise RpcError(
                    RPC_ERROR_INVALID_REQUEST,
                    f"unsupported tools.{BASH_TOOL_SETTINGS_KEY} fields: "
                    + ", ".join(unsupported_bash),
                )
            if BASH_ALLOWED_ENV_KEY in bash:
                try:
                    bash[BASH_ALLOWED_ENV_KEY] = normalize_env_keys(
                        bash[BASH_ALLOWED_ENV_KEY],
                        field_name=(f"tools.{BASH_TOOL_SETTINGS_KEY}.{BASH_ALLOWED_ENV_KEY}"),
                    )
                except ValueError as error:
                    raise RpcError(RPC_ERROR_INVALID_REQUEST, str(error)) from error
        subagent = value.get("subagent")
        if subagent is not None and not isinstance(subagent, dict):
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "params.tools.subagent must be an object",
            )
        if isinstance(subagent, dict) and "allowed_agents" in subagent:
            _validate_string_list(
                "tools.subagent.allowed_agents",
                subagent["allowed_agents"],
            )
        return dict(value)
    if key in ("custom_system_prompt_enabled", "librarian_enabled", "project_memory_enabled"):
        if not isinstance(value, bool):
            raise RpcError(RPC_ERROR_INVALID_REQUEST, f"params.{key} must be a boolean")
        return value
    if key == "compaction_policy":
        if value is None:
            return None
        try:
            from core.settings.normalizers import normalize_compaction_policy

            return normalize_compaction_policy(value)
        except Exception as exc:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    if key == "tool_loading":
        if value is None:
            return None
        try:
            return normalize_tool_loading(value)
        except ValueError as exc:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    if key == "permission_profile":
        return validate_profile_selection(state, value) if value is not None else None
    if key == "permission_rules":
        # ``null`` removes the Agent's own rules: it inherits the shared default,
        # else it has full access.
        if value is None:
            return None
        try:
            return normalize_permission_rules(value)
        except PermissionRulesError as exc:
            raise RpcError(RPC_ERROR_INVALID_REQUEST, f"params.{exc}") from exc
    raise RpcError(RPC_ERROR_INVALID_REQUEST, f"unsupported agent field: {key}")


def _validate_memory_prompt_mode(value: Any) -> str:
    if not isinstance(value, str) or value not in MEMORY_PROMPT_MODES:
        allowed = ", ".join(repr(item) for item in MEMORY_PROMPT_MODES)
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.memory_prompt_mode must be one of: {allowed}",
        )
    return value


def _validate_temperature(
    value: Any,
    *,
    label: str = "params.temperature",
    allow_none: bool = False,
) -> float | None:
    try:
        return validate_temperature(value, label=label, allow_none=allow_none)
    except SettingsValidationError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc


def _validate_thinking_effort(
    value: Any,
    *,
    label: str = "params.thinking_effort",
    allow_none: bool = False,
) -> str | None:
    try:
        return validate_thinking_effort(value, label=label, allow_none=allow_none)
    except SettingsValidationError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return the registered agent RPC handlers."""

    return {
        "agent.list": _list_agents,
        "agent.reorder": _reorder_agents,
        "agent.get": _get_agent,
        "agent.suggest_description": _suggest_agent_description,
        "agent.soul.get": _get_agent_soul,
        "agent.soul.set": _set_agent_soul,
        "agent.create": guard_profile_assignment(_create_agent),
        "agent.update": guard_profile_assignment(_update_agent),
        "agent.apply_access_defaults": _apply_access_defaults,
        "agent.new_tools": _new_tools,
        "agent.apply_new_tools": _apply_new_tools,
        "agent.rename": _rename_agent,
        "agent.delete": _delete_agent,
    }
