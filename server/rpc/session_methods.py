"""Session methods.

Blocking work that reads or writes Sessions, including Agent store reads that
verify an Identity Agent's current-Session pointer, runs on the Session
database's worker pool (``ChatSessionManager.run_async``). Standalone Agent
resolution uses the resolver's own async API.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import replace
from typing import Any, cast

from core.activity import IDLE
from core.agents import APP_CHAT_PROFILES, BUILTIN_AGENT_IDS
from core.archive import ArchiveSubjectInUseError
from core.channels import ChannelConfigError
from core.chat.commands import create_side_chat
from core.chat.errors import ChatSessionError
from core.chat.messages import ChatMessage
from core.compaction import COMPACTION_POLICY_META_KEY, effective_compaction_policy
from core.computers.policy import working_directory_execution
from core.projects import (
    AGENT_OVERRIDE_FIELDS,
    AgentOverrides,
    AgentResolutionError,
    InvalidAgentAddressError,
    ProjectNotFoundError,
    format_agent_address,
    parse_agent_address,
)
from core.projects.projects import SshProjectAccessError
from core.runs import RunAdmissionBlockedError
from core.runtime._setup import setup_agent
from core.sessions import (
    FORK_SOURCE_META_KEY,
    SESSION_ID_PATTERN,
    SIDE_CHAT_LAUNCH_PREFIX,
    SessionAddress,
    SessionListCursor,
    SessionListFilters,
    SessionListPage,
    SessionProjectGrouping,
)
from core.sessions.errors import SessionNotFoundError
from core.subagents.links import descendants
from core.tools.update_plan import PLAN_META_KEY
from core.utils.errors import StorageError
from core.utils.logging import get_logger
from core.utils.ssh_authority import ssh_work_allowed, ssh_work_scope
from core.utils.timestamps import format_canonical_timestamp, is_canonical_timestamp
from server.events import (
    RESOURCE_KIND_AGENTS,
    RESOURCE_KIND_PROJECTS,
)
from server.rpc._session_execution import (
    check_existing_ssh_selection,
    check_project_ssh_selection,
    checked_ssh_directory,
    describe_session_execution,
    optional_execution,
    optional_ssh_directory,
    require_user_managed_session,
    set_session_execution,
)
from server.rpc._session_reads import resolve_session, show_session
from server.rpc.agent_refs import _agent_reference_lock, _guard_agent_lifecycle
from server.rpc.archive_methods import not_purged, purge_permanently
from server.rpc.dispatcher import RpcMethodHandler
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import (
    RPC_ERROR_AGENT_NOT_FOUND,
    RPC_ERROR_DOMAIN,
    RPC_ERROR_INPUT_CONFLICT,
    RPC_ERROR_INVALID_REQUEST,
    RPC_ERROR_SESSION_BUSY,
    RPC_ERROR_SESSION_IN_USE,
    RpcError,
)
from server.rpc.event_bridge import (
    publish_archived_sessions,
    publish_resource_changed,
    publish_session_changed,
    session_activity_service,
    waiting_for_payload,
)
from server.rpc.payloads import _global_compaction_policy_loader
from server.rpc.validation import (
    _optional_agent_overrides,
    _optional_bool,
    _optional_positive_integer,
    _optional_string,
    _optional_working_project,
    _reject_unsupported,
    _required_agent_address,
    _required_session_address,
    _required_string,
    _validate_string_list,
    rpc_request_fields,
)

JsonObject = dict[str, Any]

_LOGGER = get_logger("server.rpc.agents")

SESSION_LIST_DEFAULT_LIMIT = 100

SESSION_LIST_MAX_LIMIT = 100

SESSION_LIST_MAX_AGENT_BATCH = 100


async def app_chat_model(runtime: Any, configured: str | None) -> str:
    """Resolve the Model for a specialist independently of the first Agent's capabilities."""
    if configured:
        return configured
    initial = await runtime.chat_sessions.run_async(setup_agent, runtime)
    model = initial.model if initial is not None else None
    if isinstance(model, str) and model:
        return model
    raise RpcError(
        RPC_ERROR_INVALID_REQUEST,
        "Choose a Model in first setup or set the default Agent Model to use app chat.",
    )


@_guard_agent_lifecycle
async def _create_app_chat(state: Any, params: JsonObject) -> JsonObject:
    """Start a canonical specialist Session, or recover the caller's exact launch."""
    _reject_unsupported(params, {"profile", "session_id"}, "session.create_app_chat")
    profile_id = _required_string(params, "profile")
    session_id = _optional_string(params, "session_id")
    if session_id is not None and SESSION_ID_PATTERN.fullmatch(session_id) is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.session_id is not a valid Session id")
    profile = APP_CHAT_PROFILES.get(profile_id)
    if profile is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, f"Unknown app chat profile: {profile_id}")
    sessions = state.runtime.chat_sessions
    # An older installation may already have a user's Agent with the same id.
    agent = await sessions.run_async(state.runtime.agents.builtin_agent, profile.builtin)
    if agent is None:
        raise RpcError(RPC_ERROR_AGENT_NOT_FOUND, f"The {profile_id} app chat Agent is unavailable")
    if session_id is not None:
        address = SessionAddress(None, agent.id, session_id)
        try:
            async with state.chat_runs.prepare_admission(
                agent.id, project_id=None, session_id=session_id
            ):
                launch_id = await sessions.metadata_value_async(address, "app_chat_launch_id")
                existing = await sessions.get_async(address)
        except SessionNotFoundError:
            pass
        else:
            if launch_id != session_id:
                raise RpcError(
                    RPC_ERROR_INPUT_CONFLICT, "Session id already belongs to a different launch"
                )
            return {
                "agent_id": agent.id,
                "session_id": session_id,
                "generation_id": existing.generation_id,
            }
    target: JsonObject = {
        "agent_id": agent.id,
        "session_id": session_id,
        "working_project_id": None,
    }
    if not agent.model:
        target["agent_overrides"] = {"model": await app_chat_model(state.runtime, agent.model)}
    created = await _create_session(
        state,
        target,
        initial_metadata={"app_chat_launch_id": session_id} if session_id is not None else None,
        include_generation=True,
    )
    return {
        "agent_id": agent.id,
        "session_id": created["session_id"],
        "generation_id": created["generation_id"],
    }


async def _create_session(
    state: Any,
    params: JsonObject,
    *,
    initial_messages: Sequence[ChatMessage] = (),
    initial_metadata: JsonObject | None = None,
    include_generation: bool = False,
    expected_agent_created_at: str | None = None,
) -> JsonObject:
    agent_id, project_id = _required_agent_address(params, "agent_id")
    session_id = _optional_string(params, "session_id")
    make_current = _optional_bool(params, "make_current", default=False)
    if make_current and project_id is not None:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "make_current is only available for Identity Agents. "
            "Omit it to create a Session for the Project Agent. Nothing was changed.",
        )
    overrides = _optional_agent_overrides(params, allow_clear=False)
    execution = optional_execution(state, params)
    directory = optional_ssh_directory(params, project_id)
    requested_project = (
        None if directory is not None else _optional_working_project(params, project_id)
    )
    chat_sessions = state.runtime.chat_sessions
    resolver = state.runtime.agent_resolver
    working_project_id: str | None = None

    def create_session() -> Any:
        created = chat_sessions.create(
            agent_id,
            session_id=session_id,
            project_id=project_id,
            actor="rpc",
            ssh_directory=directory,
            working_project_id=working_project_id if project_id is None else None,
            metadata={
                **(initial_metadata or {}),
                **AgentOverrides(**(overrides or {}))
                .capture(agent)
                .capture_access(agent)
                .session_metadata(),
                **({"execution": execution} if execution is not None else {}),
            },
            **({"initial_messages": initial_messages} if initial_messages else {}),
        )
        if make_current and project_id is None:
            state.runtime.agents.update(agent_id, current_session_id=created.id)
        return created

    try:
        async with state.chat_runs.prepare_admission(
            agent_id, project_id=project_id, session_id=session_id
        ) as preparation:
            # One resolver seam validates both sources: identity agents through the
            # store, project agents through the team scan. The session is then created
            # under the matching anchor (identity dir vs. project anchor).
            await check_project_ssh_selection(state, project_id, execution=execution)
            agent = await resolver.resolve_agent_async(
                project_id,
                agent_id,
                **({"new_session_overrides": AgentOverrides(**overrides)} if overrides else {}),
                **({"require_model": False} if expected_agent_created_at is not None else {}),
            )
            if (
                expected_agent_created_at is not None
                and agent.created_at != expected_agent_created_at
            ):
                raise RpcError(RPC_ERROR_INPUT_CONFLICT, "The intended Agent has been replaced.")
            # The Session works in this Project for its whole life: the requested
            # one (it must exist), the Workspace (null), or the Agent's default
            # Project; a Team Agent's Session in its Team's Project.
            working_project_id = await resolver.resolve_working_project_async(
                project_id, agent, requested=requested_project
            )
            project_directory = await check_project_ssh_selection(
                state, working_project_id, execution=execution
            )
            if directory is not None:
                if session_id is not None and await chat_sessions.run_async(
                    chat_sessions.exists, SessionAddress(project_id, agent_id, session_id)
                ):
                    raise ChatSessionError(f"session already exists: {session_id}")
                directory = await checked_ssh_directory(directory)
            await preparation.bind_working_project(working_project_id)
            session = await chat_sessions.run_async(create_session)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    # Session creation is the single emit point for the sessions channel: it also
    # covers /new and /handoff, which create their session through here. Other
    # windows refresh their session list (and the make-current marking) for this
    # agent; they do NOT switch to the new session. Scoped to the new Session so
    # windows not listing this Agent ignore it.
    publish_session_changed(state, SessionAddress(project_id, agent_id, session.id))
    response: JsonObject = {
        "agent_id": agent_id,
        "session_id": session.id,
        "working_project_id": working_project_id,
    }
    response["agent_overrides"] = AgentOverrides(**(overrides or {})).capture(agent).as_dict()
    if include_generation:
        response["generation_id"] = session.generation_id
    if directory is not None:
        response["ssh_directory"] = directory.to_dict()
    effective_directory = directory or project_directory
    if execution is not None or effective_directory is not None:
        response["execution"] = working_directory_execution(execution, effective_directory)
    return response


@_guard_agent_lifecycle
async def _set_session_agent_overrides(state: Any, params: JsonObject) -> JsonObject:
    """Set or clear some of one Session's Agent overrides; other fields keep their value."""
    _reject_unsupported(
        params,
        rpc_request_fields("session.set_agent_overrides"),
        "session.set_agent_overrides",
    )
    address = _required_session_address(params)
    changes = _optional_agent_overrides(params, allow_clear=True)
    if not changes:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.agent_overrides must name at least one of: " + ", ".join(AGENT_OVERRIDE_FIELDS),
        )
    remember = _optional_bool(params, "remember", default=False)
    expected_model = (
        _required_string(params, "expected_model") if "expected_model" in params else None
    )
    expected_generation_id = (
        _required_string(params, "expected_generation_id")
        if "expected_generation_id" in params
        else None
    )
    if remember and (expected_model is not None or expected_generation_id is not None):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "expected_model and expected_generation_id require a Session-only change.",
        )
    await require_user_managed_session(state, address)
    try:
        if remember:
            overrides = await state.runtime.chat_sessions.run_async(
                state.runtime.agent_resolver.remember_session_settings, address, changes
            )
        else:
            overrides = await state.runtime.agent_resolver.update_session_overrides_async(
                address,
                changes,
                expected_model=expected_model,
                expected_generation_id=expected_generation_id,
            )
        effective = await state.runtime.chat_sessions.run_async(
            state.runtime.agent_resolver.effective_config,
            address.project_id,
            address.agent_id,
            session_id=address.session_id,
        )
    except Exception as exc:
        if expected_generation_id is not None and isinstance(exc, SessionNotFoundError):
            raise RpcError(
                "session_not_found", "The selected Session is no longer available."
            ) from exc
        raise _map_expected_error(exc) from exc
    publish_session_changed(state, address)
    if remember:
        publish_resource_changed(
            state, RESOURCE_KIND_PROJECTS if address.project_id else RESOURCE_KIND_AGENTS
        )
    _LOGGER.info(
        "Session agent overrides updated (agent=%s session=%s fields=%s)",
        format_agent_address(address.agent_id, address.project_id),
        address.session_id,
        ",".join(sorted(changes)),
    )
    return {
        "agent_id": format_agent_address(address.agent_id, address.project_id),
        "session_id": address.session_id,
        "agent_overrides": overrides.as_dict(),
        "effective": {name: effective[name] for name in AGENT_OVERRIDE_FIELDS if name in effective},
    }


@_guard_agent_lifecycle
async def _set_session_fast_mode(state: Any, params: JsonObject) -> JsonObject:
    """Persist the speed preference for this Session's next Chat request."""
    _reject_unsupported(
        params, rpc_request_fields("session.set_fast_mode"), "session.set_fast_mode"
    )
    address = _required_session_address(params)
    enabled = params.get("enabled")
    if not isinstance(enabled, bool):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.enabled must be true or false")
    sessions = state.runtime.chat_sessions
    await require_user_managed_session(state, address)
    try:
        previous, updated = await sessions.run_async(
            sessions.mutate_metadata_with_previous,
            address,
            lambda metadata: metadata.update({"fast_mode": enabled}),
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if previous.get("fast_mode", False) != updated["fast_mode"]:
        _LOGGER.info(
            "Session speed preference updated (agent=%s session=%s)",
            format_agent_address(address.agent_id, address.project_id),
            address.session_id,
        )
        publish_session_changed(state, address)
    return {"fast_mode": enabled}


async def _delete_session(state: Any, params: JsonObject) -> JsonObject:
    """Archive one session and report where the viewing accessor should land.

    Decisions baked in: the session moves into an archive entry, not hard-deleted
    (#1, recoverable), unless ``permanent`` purges that entry right after the
    archive; deletion is refused while a run is active or queued on it
    (#4) and while a Bootstrap job or Cron job pins it; the
    response carries ``next_session_id`` for #2 navigation; and the removed
    session is dropped from the active recall index immediately (#6). Channel-
    bound and sub-agent sessions need no special handling — a channel session
    simply resumes empty on the next inbound message, and an active sub-agent
    child is already covered by the per-session busy guard.
    """
    _reject_unsupported(params, rpc_request_fields("session.delete"), "session.delete")

    address = _required_session_address(params)
    permanent = _optional_bool(params, "permanent", default=False)
    try:
        # Validate the owner, but archiving a conversation needs no runnable Model.
        await state.runtime.agent_resolver.resolve_agent_async(
            address.project_id, address.agent_id, require_model=False
        )
        try:
            async with _agent_reference_lock(state):
                outcome = await state.runtime.archive.archive_session(address)
        except ArchiveSubjectInUseError as exc:
            raise RpcError(
                RPC_ERROR_SESSION_IN_USE,
                f"cannot delete Session referenced by {', '.join(exc.references)}",
                data={"references": [dict(reference) for reference in exc.details]},
            ) from exc
        except RunAdmissionBlockedError as exc:
            raise RpcError(
                RPC_ERROR_SESSION_BUSY,
                "This Session or one of its Reflection Sessions has an active or queued Run. "
                "Wait until it finishes or stop it, then try again.",
            ) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    # Same emit point as session.create/rename: other windows on this agent
    # refresh their list (and the current marking), scoped to the agent. The
    # scope names each archived Session and its landing so windows still
    # displaying or holding it release it and follow, like the deleting window.
    owner = (address.project_id, address.agent_id)
    landings = await publish_archived_sessions(
        state,
        outcome.addresses,
        landings={owner: outcome.next_session_id} if address.project_id is None else None,
    )
    # Re-aiming the identity current pointer is an agent-config change, so refresh
    # agent state in other windows (the current marking + return-to-current path).
    if outcome.was_current:
        publish_resource_changed(state, RESOURCE_KIND_AGENTS)
    # The purge runs after the reference lock is released; it needs none.
    purge = (
        await purge_permanently(state, outcome.entry_id)
        if permanent
        else {"archive_entry_id": outcome.entry_id, **not_purged()}
    )
    return {
        "agent_id": address.agent_id,
        "session_id": address.session_id,
        "next_session_id": landings.get(owner),
        **purge,
    }


# Newest Sessions each Project group of ``session.project_groups`` shows.
SESSION_PROJECT_GROUP_DEFAULT_LIMIT = 5

SESSION_PROJECT_GROUP_MAX_LIMIT = 20


def _session_list_filters(params: JsonObject) -> SessionListFilters:
    return SessionListFilters(
        include_subagents=_optional_bool(params, "include_subagents", default=True),
        include_memory_reflections=_optional_bool(
            params, "include_memory_reflections", default=True
        ),
        include_skill_reflections=_optional_bool(params, "include_skill_reflections", default=True),
        include_cron=_optional_bool(params, "include_cron", default=True),
        include_channels=_optional_bool(params, "include_channels", default=True),
        split_pinned=_optional_bool(params, "split_pinned", default=False),
    )


class _SessionListProjection:
    """Share one view of inherited Compaction Policy across every page in a reply."""

    def __init__(self, state: Any, *, compact: bool) -> None:
        self._state = state
        self._compact = compact
        self._run_manager = state.runtime.chat_run_manager
        self._activity = session_activity_service(state)
        self._load_global_policy = _global_compaction_policy_loader(state)
        self._global: JsonObject | None = None
        self._agent_policies: dict[str, JsonObject | None] = {}

    def page(self, page: SessionListPage) -> JsonObject:
        return {
            "sessions": self.rows(page.sessions),
            "pinned": self.rows(page.pinned),
            "next_cursor": _session_list_cursor_payload(page.next_cursor),
            "total_count": page.total_count,
        }

    def shared_fields(self) -> JsonObject:
        if not self._compact:
            return {}
        return {
            "compaction_policy_defaults": {
                "global": self._global,
                "agents": {
                    address: policy
                    for address, policy in self._agent_policies.items()
                    if policy is not None
                },
            }
        }

    def _inherited_policy(
        self, agent_address: str, agent_id: str, project_id: str | None
    ) -> JsonObject:
        if agent_address not in self._agent_policies:
            configured = _listed_agent_policy(self._state, project_id, agent_id)
            self._agent_policies[agent_address] = (
                effective_compaction_policy(None, configured, self._load_global_policy)
                if isinstance(configured, dict)
                else None
            )
        policy = self._agent_policies[agent_address]
        if policy is not None:
            return policy
        if self._global is None:
            self._global = effective_compaction_policy(None, None, self._load_global_policy)
        return self._global

    def rows(self, summaries: Sequence[JsonObject]) -> list[JsonObject]:
        rows = []
        for summary in summaries:
            session = (
                {
                    field: value
                    for field, value in summary.items()
                    if value is not None or field == "working_project_id"
                }
                if self._compact
                else dict(summary)
            )
            session_id = session.get("id")
            agent_id = session.pop("agent_id", None)
            raw_project_id = session.pop("project_id", None)
            if not isinstance(agent_id, str):
                rows.append(session)
                continue
            project_id = raw_project_id if isinstance(raw_project_id, str) else None
            address = session["agent_address"] = format_agent_address(agent_id, project_id)
            active = isinstance(session_id, str) and (
                self._run_manager.active_run(
                    agent_id=agent_id, session_id=session_id, project_id=project_id
                )
                is not None
            )
            if active or not self._compact:
                session["has_active_run"] = active
            current = (
                self._activity.state(SessionAddress(project_id, agent_id, session_id))
                if self._activity is not None and isinstance(session_id, str)
                else IDLE
            )
            if current.state != "idle" or not self._compact:
                session["activity_state"] = current.state
            if current.work_started_at is not None:
                session["work_started_at"] = format_canonical_timestamp(current.work_started_at)
            elif not self._compact:
                session["work_started_at"] = None
            if current.waiting_for or not self._compact:
                session["waiting_for"] = waiting_for_payload(current.waiting_for)
            override = session.pop(COMPACTION_POLICY_META_KEY, None)
            if isinstance(override, dict):
                session["compaction_policy_override"] = dict(override)
                session["compaction_policy_effective"] = effective_compaction_policy(
                    override, None, self._load_global_policy
                )
            else:
                inherited = self._inherited_policy(address, agent_id, project_id)
                if not self._compact:
                    session["compaction_policy_override"] = None
                    session["compaction_policy_effective"] = inherited
            rows.append(session)
        return rows


def _listed_agent_policy(state: Any, project_id: str | None, agent_id: str) -> Any:
    """Resolve the Agent's Policy for listing, falling back for a removed Agent."""
    try:
        if project_id is not None:
            project = state.runtime.projects.get(project_id)
            if project.ssh_directory is not None:
                return project.overrides.get(agent_id, {}).get("compaction_policy")
        # Repointing a local Project during a list must avoid opening an SSH
        # connection on the Session database worker.
        with ssh_work_scope(False):
            agent = state.runtime.agent_resolver.resolve_agent(
                project_id, agent_id, require_model=False
            )
    except AgentResolutionError, ProjectNotFoundError, SshProjectAccessError:
        return None
    return getattr(agent, "compaction_policy", None)


def _session_project_grouping(state: Any) -> tuple[SessionProjectGrouping, tuple[str, ...]]:
    """Group by the registered Projects; the built-in Agents' Sessions stay out."""
    projects = state.runtime.projects.list()
    # All registered ids belong in the database grouping, so a hidden Project's
    # Sessions cannot turn up in the no-Project group or its count.
    visible = tuple(
        project.project_id
        for project in projects
        if project.ssh_directory is None or ssh_work_allowed()
    )
    grouping = SessionProjectGrouping(
        project_ids=tuple(project.project_id for project in projects),
        excluded_agent_ids=tuple(
            agent_id
            for kind, agent_id in BUILTIN_AGENT_IDS.items()
            if state.runtime.agents.builtin_problem(kind) is None
        ),
    )
    return grouping, visible


def _session_list_page_payload(state: Any, page: SessionListPage, *, compact: bool) -> JsonObject:
    projection = _SessionListProjection(state, compact=compact)
    return {**projection.page(page), **projection.shared_fields()}


async def _list_sessions(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params,
        rpc_request_fields("session.list"),
        "session.list",
    )
    compact = _optional_bool(params, "compact", default=False)
    if sum(key in params for key in ("agent_id", "agent_ids", "working_project_id")) > 1:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "session.list accepts at most one of params.agent_id, params.agent_ids "
            "or params.working_project_id",
        )
    limit = (
        _optional_positive_integer(params, "limit", max_value=SESSION_LIST_MAX_LIMIT)
        or SESSION_LIST_DEFAULT_LIMIT
    )
    filters = _session_list_filters(params)
    cursor = _session_list_cursor(params.get("cursor"), split_pinned=filters.split_pinned)
    if "working_project_id" in params:
        if "parent_session_id" in params or "parent_agent_id" in params:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST, "Parent and Working Project filters cannot be combined"
            )
        return await _list_project_sessions(state, params, limit, cursor, filters, compact=compact)
    requested_addresses = (
        [_required_string(params, "agent_id")]
        if "agent_id" in params
        else _validate_string_list("agent_ids", params["agent_ids"])
        if "agent_ids" in params
        else None
    )
    if requested_addresses is not None and len(requested_addresses) > SESSION_LIST_MAX_AGENT_BATCH:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            f"params.agent_ids must contain at most {SESSION_LIST_MAX_AGENT_BATCH} addresses",
        )
    parsed_addresses: list[tuple[str, str, str | None]] = []
    seen_addresses: set[str] = set()
    for requested_address in requested_addresses or ():
        agent_id, project_id = _required_agent_address({"agent_id": requested_address}, "agent_id")
        canonical_address = format_agent_address(agent_id, project_id)
        if canonical_address in seen_addresses:
            continue
        seen_addresses.add(canonical_address)
        parsed_addresses.append((canonical_address, agent_id, project_id))

    required_address = _session_list_required_address(params.get("required_session"))
    if required_address is not None:
        required_owner = format_agent_address(
            required_address.agent_id, required_address.project_id
        )
        if requested_addresses is not None and required_owner not in seen_addresses:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                "params.required_session must belong to one of the listed Agent addresses",
            )

    parent_id = _optional_string(params, "parent_session_id")
    parent_agent = _optional_string(params, "parent_agent_id")
    if parent_agent is not None and parent_id is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "parent_agent_id requires parent_session_id")
    if parent_id is not None and required_address is not None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "parent_session_id excludes required_session")

    def load_sessions() -> JsonObject:
        selected_filters = filters
        if parent_id is not None:
            selected_filters = replace(
                filters,
                parent=resolve_session(
                    state, parent_id, parent_agent, agent_option="--parent-agent"
                ),
            )
        page = state.runtime.chat_sessions.list_summaries_page(
            (
                [(project_id, agent_id) for _address, agent_id, project_id in parsed_addresses]
                if requested_addresses is not None
                else None
            ),
            limit=limit,
            cursor=cursor,
            filters=selected_filters,
            required_address=required_address,
        )
        return _session_list_page_payload(state, page, compact=compact)

    try:
        return cast(JsonObject, await state.runtime.chat_sessions.run_async(load_sessions))
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _list_project_sessions(
    state: Any,
    params: JsonObject,
    limit: int,
    cursor: SessionListCursor | None,
    filters: SessionListFilters,
    *,
    compact: bool,
) -> JsonObject:
    """One page of the Sessions of every Agent that work in one Project group.

    ``working_project_id`` names a registered Project, or is null for the
    Sessions that work in none (the Workspace, or a Project no longer
    registered); see ``session.project_groups``.
    """
    project_id = params["working_project_id"]
    if project_id is not None and (not isinstance(project_id, str) or not project_id.strip()):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.working_project_id must be a Project id or null",
        )
    if "required_session" in params:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.required_session lists by Agent; it excludes params.working_project_id",
        )

    def load_sessions() -> JsonObject:
        grouping, visible = _session_project_grouping(state)
        if project_id is not None and project_id not in visible:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST,
                f"params.working_project_id names no registered Project: {project_id}",
            )
        page = state.runtime.chat_sessions.list_project_page(
            grouping, project_id, limit=limit, cursor=cursor, filters=filters
        )
        return _session_list_page_payload(state, page, compact=compact)

    try:
        return cast(JsonObject, await state.runtime.chat_sessions.run_async(load_sessions))
    except RpcError:
        raise
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _list_session_project_groups(state: Any, params: JsonObject) -> JsonObject:
    """The newest Sessions of every Agent, grouped by the Project they work in.

    One group per registered Project in the user's Project order (``project.list``),
    also without Sessions, and a last group with ``project_id`` null for the
    Sessions that work in no registered Project (the Workspace, or a Project no
    longer registered). Global-scope Sessions of the built-in Agents are left
    out. Each group is a ``session.list`` page that ``session.list`` with
    ``working_project_id`` and its ``next_cursor`` continues.
    """
    _reject_unsupported(
        params, rpc_request_fields("session.project_groups"), "session.project_groups"
    )
    compact = _optional_bool(params, "compact", default=False)
    limit = (
        _optional_positive_integer(params, "limit", max_value=SESSION_PROJECT_GROUP_MAX_LIMIT)
        or SESSION_PROJECT_GROUP_DEFAULT_LIMIT
    )
    filters = _session_list_filters(params)

    def load_groups() -> JsonObject:
        grouping, visible = _session_project_grouping(state)
        pages = state.runtime.chat_sessions.list_project_groups(
            grouping, limit=limit, filters=filters
        )
        projection = _SessionListProjection(state, compact=compact)
        return {
            "groups": [
                {
                    "project_id": project_id,
                    **projection.page(pages[project_id]),
                }
                for project_id in (*visible, None)
            ],
            **projection.shared_fields(),
        }

    try:
        return cast(JsonObject, await state.runtime.chat_sessions.run_async(load_groups))
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _get_session(state: Any, params: JsonObject) -> JsonObject:
    """Return one live Session's list summary by exact address, or ``None``.

    A point read for callers that need one Session's titles and provenance
    (such as its Parent Session link) without paging the Agent's Session list.
    The row matches a ``session.list`` row except that Compaction Policy and
    active-Run fields are not resolved.
    """
    _reject_unsupported(params, rpc_request_fields("session.get"), "session.get")
    address = _required_session_address(params)
    try:
        chat_sessions = state.runtime.chat_sessions

        def read() -> JsonObject | None:
            summary = chat_sessions.summary(address, metadata_keys=("execution", PLAN_META_KEY))
            if summary is None:
                return None
            summary["execution"] = describe_session_execution(state, summary)
            return cast(JsonObject, summary)

        summary = await chat_sessions.run_async(read)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if summary is None:
        return {"session": None}
    session = dict(summary)
    session.pop("agent_id", None)
    session.pop("project_id", None)
    session.pop(COMPACTION_POLICY_META_KEY, None)
    session["agent_address"] = format_agent_address(address.agent_id, address.project_id)
    return {"session": session}


async def _session_change_stats(state: Any, params: JsonObject) -> JsonObject:
    """Return the lines one live Session's own Runs changed, with its changed files.

    ``change_stats`` is ``{files, added, removed, file_stats}`` or ``None``
    when the Session changed no file; ``session.list`` rows carry the totals.
    With ``include_subagents``, the Runs of its Sub-Agents at every depth count
    as its own and ``subagents`` names how many Sub-Agent Sessions were merged.
    """
    _reject_unsupported(params, rpc_request_fields("session.change_stats"), "session.change_stats")
    address = _required_session_address(params)
    include_subagents = _optional_bool(params, "include_subagents", default=False)
    chat_sessions = state.runtime.chat_sessions

    def read() -> JsonObject:
        merged = (
            [link.session for link in descendants(chat_sessions, address)]
            if include_subagents
            else []
        )
        result: JsonObject = {"change_stats": chat_sessions.change_stats(address, merged=merged)}
        if include_subagents:
            result["subagents"] = len(merged)
        return result

    try:
        return cast(JsonObject, await chat_sessions.run_async(read))
    except Exception as exc:
        raise _map_expected_error(exc) from exc


def _session_list_cursor(value: Any, *, split_pinned: bool) -> SessionListCursor | None:
    if value is None:
        return None

    def position(data: Any, key: str) -> tuple[str, SessionAddress]:
        if not isinstance(data, dict) or set(data) != {key, "agent_id", "session_id"}:
            raise RpcError(
                RPC_ERROR_INVALID_REQUEST, "params.cursor must be a session.list cursor object"
            )
        if not is_canonical_timestamp(data[key]):
            raise RpcError(RPC_ERROR_INVALID_REQUEST, f"params.cursor.{key} is invalid")
        agent_id, project_id = _required_agent_address(data, "agent_id")
        return data[key], SessionAddress(project_id, agent_id, _required_string(data, "session_id"))

    if split_pinned and isinstance(value, dict) and "pinned" in value:
        activity = dict(value)
        pinned = position(activity.pop("pinned"), "pinned_at")
        return SessionListCursor(
            position(activity, "last_activity_at") if activity else None, pinned
        )
    return SessionListCursor(position(value, "last_activity_at"))


def _session_list_cursor_payload(cursor: SessionListCursor | None) -> JsonObject | None:
    if cursor is None:
        return None

    def position(key: str, item: tuple[str, SessionAddress]) -> JsonObject:
        timestamp, address = item
        return {
            key: timestamp,
            "agent_id": format_agent_address(address.agent_id, address.project_id),
            "session_id": address.session_id,
        }

    data = position("last_activity_at", cursor.activity) if cursor.activity else {}
    if cursor.pinned:
        data["pinned"] = position("pinned_at", cursor.pinned)
    return data


def _session_list_required_address(value: Any) -> SessionAddress | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"agent_id", "session_id"}:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST,
            "params.required_session must contain agent_id and session_id",
        )
    agent_id, project_id = _required_agent_address(value, "agent_id")
    session_id = _required_string(value, "session_id")
    return SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session_id)


async def _list_session_activity(state: Any, params: JsonObject) -> JsonObject:
    """Return completion-only Session activity for a batch of Agent addresses.

    One Session-store read covers every address. An address without live
    completed Sessions, including an unknown Agent, returns an empty list.
    """
    _reject_unsupported(
        params, rpc_request_fields("session.activity_list"), "session.activity_list"
    )
    requested_addresses = _validate_string_list("agent_ids", params.get("agent_ids"))
    scopes: list[tuple[str | None, str]] = []
    for requested_address in requested_addresses:
        agent_id, project_id = _required_agent_address({"agent_id": requested_address}, "agent_id")
        scopes.append((project_id, agent_id))
    scopes = list(dict.fromkeys(scopes))
    if not scopes:
        return {"agents": []}

    try:
        chat_sessions = state.runtime.chat_sessions
        activity = await chat_sessions.run_async(chat_sessions.list_completion_activity, scopes)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {
        "agents": [
            {
                "agent_id": agent_id,
                "project_id": project_id,
                "sessions": activity[(project_id, agent_id)],
            }
            for project_id, agent_id in scopes
        ]
    }


async def _mark_session_read(state: Any, params: JsonObject) -> JsonObject:
    """Acknowledge displayed Runs, optionally including all earlier results."""
    _reject_unsupported(params, rpc_request_fields("session.mark_read"), "session.mark_read")
    address = _required_session_address(params)
    if sum(field in params for field in ("run_id", "run_ids", "through")) != 1:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "Send run_id, 1-200 run_ids, or through")
    try:
        sessions = state.runtime.chat_sessions
        if "through" in params:
            through = _required_string(params, "through")
            activity = await sessions.run_async(
                sessions.notifications.mark_read, address, through=through
            )
        elif "run_ids" in params:
            run_ids = _validate_string_list("run_ids", params["run_ids"])
            if not 1 <= len(run_ids) <= 200:
                raise RpcError(RPC_ERROR_INVALID_REQUEST, "Send 1-200 run_ids")
            activity = await sessions.run_async(sessions.notifications.mark_read, address, run_ids)
        else:
            activity = await sessions.mark_terminal_run_read_async(
                address, _required_string(params, "run_id")
            )
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    return {
        "agent_id": format_agent_address(address.agent_id, address.project_id),
        "session_id": address.session_id,
        **activity,
    }


async def _notification_status(state: Any, params: JsonObject) -> JsonObject:
    from core.automation.cron import CronJobNotFoundError
    from core.sessions.notifications import notification_allowed

    _reject_unsupported(
        params, rpc_request_fields("session.notification_status"), "session.notification_status"
    )
    address = _required_session_address(params)
    run_id = _required_string(params, "run_id")
    sessions = state.runtime.chat_sessions
    try:
        result = await sessions.run_async(sessions.notifications.run_status, address, run_id)
        policy = result.get("policy", "muted")
        if schedule_id := result.get("schedule_id"):
            try:
                policy = state.runtime.cron_service.get_job(schedule_id).notification_policy
            except CronJobNotFoundError:
                policy = "muted"
        return {
            "allowed": bool(
                result["eligible"]
                and not result["is_read"]
                and notification_allowed(policy, result.get("status", ""))
            )
        }
    except Exception as error:
        raise _map_expected_error(error) from error


async def _set_notification_policy(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(
        params, rpc_request_fields("session.notification_policy"), "session.notification_policy"
    )
    address = _required_session_address(params)
    policy = _required_string(params, "policy")
    if policy not in {"all", "errors", "muted"}:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "policy must be all, errors or muted")
    try:
        sessions = state.runtime.chat_sessions
        await sessions.run_async(sessions.notifications.set_policy, address, policy)
        result = await sessions.run_async(sessions.summary, address)
    except Exception as error:
        raise _map_expected_error(error) from error
    publish_session_changed(state, address)
    return {"session": result}


async def _create_side_chat(state: Any, params: JsonObject) -> JsonObject:
    """Resolve a side-chat composer's first send to one persistent child Session."""
    _reject_unsupported(
        params,
        {"agent_id", "session_id", "launch_id", "source_generation_id"},
        "session.create_side_chat",
    )
    source = _required_session_address(params)
    launch_id = _required_string(params, "launch_id")
    if SESSION_ID_PATTERN.fullmatch(source.session_id) is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.session_id is not a valid Session id")
    if SESSION_ID_PATTERN.fullmatch(launch_id) is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.launch_id is not a valid launch id")
    generation = _required_string(params, "source_generation_id")
    if SESSION_ID_PATTERN.fullmatch(generation) is None:
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "params.source_generation_id must be a generation id"
        )
    agent_address = format_agent_address(source.agent_id, source.project_id)
    source_key = f"{agent_address}/{source.session_id}/{generation}"
    try:
        checked_generation = await check_existing_ssh_selection(state, source)
        if checked_generation is not None and checked_generation != generation:
            raise RpcError(RPC_ERROR_DOMAIN, "The source Session has been replaced.")
        await state.runtime.agent_resolver.resolve_agent_async(
            source.project_id, source.agent_id, require_model=False
        )
        child = await create_side_chat(
            state.runtime.chat_sessions,
            source,
            request_id=f"{SIDE_CHAT_LAUNCH_PREFIX}{launch_id}",
            request_hash=hashlib.sha256(source_key.encode("utf-8")).hexdigest(),
            expected_source_generation_id=generation,
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    publish_session_changed(state, child.address)
    return {
        "agent_id": child.address.agent_id,
        "project_id": child.address.project_id,
        "session_id": child.id,
        "generation_id": child.generation_id,
    }


async def _fork_session(state: Any, params: JsonObject) -> JsonObject:
    """Copy a session 1:1 into a fresh id, optionally re-homed to another agent.

    A general capability: the fork is a normal, visible session that records its
    provenance (``fork_source``). Sessions owns the fork policy: Channel and
    Sub-Agent bindings stay behind so the fork is unbound, and a fork into
    another Agent leaves the pinned Skill catalog behind so the target re-pins
    its own.
    """
    _reject_unsupported(params, rpc_request_fields("session.fork"), "session.fork")

    source_agent_id, source_project_id = _required_agent_address(params, "agent_id")
    session_id = _required_string(params, "session_id")
    source_address = SessionAddress(source_project_id, source_agent_id, session_id)
    target_explicit = "target_agent_id" in params
    target_agent_id, target_project_id = _optional_fork_target(
        params, source_agent_id, source_project_id
    )

    re_homed = (target_agent_id, target_project_id) != (source_agent_id, source_project_id)

    resolver = state.runtime.agent_resolver
    try:
        # Resolve both endpoints through the one seam so an unknown source or
        # target agent fails before any file work (mirrors session.create/delete).
        generation = await check_existing_ssh_selection(state, source_address)
        await check_project_ssh_selection(state, target_project_id)
        await resolver.resolve_agent_async(source_project_id, source_agent_id, require_model=False)
        if re_homed:
            await resolver.resolve_agent_async(
                target_project_id, target_agent_id, require_model=False
            )
        fork = await state.runtime.chat_sessions.fork(
            source_address,
            expected_source_generation_id=generation,
            target_agent_id=target_agent_id if target_explicit else None,
            # Without a target the fork stays in the source's scope, which for a
            # Project Session is its Project.
            target_project_id=target_project_id,
        )
        fork_address = SessionAddress(target_project_id, target_agent_id, fork.id)
        fork_metadata = await state.runtime.chat_sessions.get_metadata_async(fork_address)
        fork_source = fork_metadata.get(FORK_SOURCE_META_KEY)
    except Exception as exc:
        raise _map_expected_error(exc) from exc

    # Same emit point as session.create: other windows on the *target* agent
    # refresh their session list so the fork shows immediately.
    publish_session_changed(state, fork_address)
    _LOGGER.info(
        "Session forked (source_agent=%s source_session=%s target_agent=%s target_session=%s)",
        format_agent_address(source_agent_id, source_project_id),
        session_id,
        format_agent_address(target_agent_id, target_project_id),
        fork.id,
    )
    return {
        "session": {
            "id": fork.id,
            "agent_id": format_agent_address(target_agent_id, target_project_id),
            "fork_source": fork_source,
        }
    }


def _optional_fork_target(
    params: JsonObject, source_agent_id: str, source_project_id: str | None
) -> tuple[str, str | None]:
    """Parse the optional ``target_agent_id`` fork destination, defaulting to source.

    Absent → fork within the source's own (agent, project). A malformed address is
    a client error surfaced as ``invalid_request`` (mirrors ``_required_agent_address``).
    """
    raw = _optional_string(params, "target_agent_id")
    if raw is None:
        return source_agent_id, source_project_id
    try:
        return parse_agent_address(raw)
    except InvalidAgentAddressError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc


async def _link_session_to_channel(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("session.link_channel"), "session.link_channel")

    agent_id = _required_string(params, "agent_id")
    session_id = _required_string(params, "session_id")
    address = SessionAddress(None, agent_id, session_id)
    channel_id = _required_string(params, "channel_id")
    platform_conv_id = _required_string(params, "platform_conv_id")

    try:
        channel_service = state.runtime.channel_service
        channel_config = await channel_service.get_channel(channel_id)
        if channel_config.agent_id != agent_id:
            raise ChannelConfigError(
                f"Channel {channel_id} belongs to agent {channel_config.agent_id}, not {agent_id}"
            )

        target = platform_conv_id
        if channel_config.platform == "whatsapp":
            if platform_conv_id != "self":
                raise ChannelConfigError("WhatsApp supports only the self chat")
            target = await channel_service.whatsapp_reply_target(channel_id)
        reply_target = {"channel_id": channel_id, "platform_target": target}

        # The metadata mutation itself rejects a missing Session.
        def link_channel(metadata: JsonObject) -> None:
            metadata.update(
                {
                    "source_channel_id": channel_id,
                    "platform": channel_config.platform,
                    "platform_conv_id": platform_conv_id,
                    "last_reply_target": reply_target,
                }
            )

        chat_sessions = state.runtime.chat_sessions
        previous, _updated = await chat_sessions.run_async(
            chat_sessions.mutate_metadata_with_previous,
            address,
            link_channel,
        )
        previous_link = (
            previous.get("source_channel_id"),
            previous.get("platform"),
            previous.get("platform_conv_id"),
            previous.get("last_reply_target"),
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if previous_link != (channel_id, channel_config.platform, platform_conv_id, reply_target):
        publish_session_changed(state, address)
        _LOGGER.info(
            "Session linked to Channel (agent=%s session=%s channel=%s)",
            agent_id,
            session_id,
            channel_id,
        )
    return {"ok": True}


async def _rename_session(state: Any, params: JsonObject) -> JsonObject:
    """Set or clear a session's display title (the WebUI rename and ``/rename``).

    Thin over the single titling seam ``chat_sessions.set_title``: an empty (or
    absent) title clears it, so the session reverts to its automatic display.
    The response carries the stored title (``None`` when cleared) so the caller
    can confirm what was applied after normalization.
    """
    _reject_unsupported(params, rpc_request_fields("session.rename"), "session.rename")

    address = _required_session_address(params)
    title = _session_title_param(params)
    try:
        stored_title = await state.runtime.chat_sessions.set_title_async(address, title)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    # A rename changes the session's list display, so other windows on this agent
    # refresh their session list — scoped to the Session like session.create.
    publish_session_changed(state, address)
    return {"agent_id": address.agent_id, "session_id": address.session_id, "title": stored_title}


async def _set_session_pinned(state: Any, params: JsonObject) -> JsonObject:
    """Pin or unpin one Session for the Session lists of every Accessor."""
    _reject_unsupported(params, rpc_request_fields("session.set_pinned"), "session.set_pinned")
    address = _required_session_address(params)
    pinned = params.get("pinned")
    if not isinstance(pinned, bool):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.pinned must be a boolean")
    try:
        pinned_at = await state.runtime.chat_sessions.set_pinned_async(address, pinned)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    publish_session_changed(state, address)
    return {
        "agent_id": address.agent_id,
        "session_id": address.session_id,
        "pinned_at": pinned_at,
    }


async def _set_session_compaction_policy(state: Any, params: JsonObject) -> JsonObject:
    """Set a full Session Policy override, or clear it back to live inheritance."""
    _reject_unsupported(
        params, rpc_request_fields("session.set_compaction_policy"), "session.set_compaction_policy"
    )
    address = _required_session_address(params)
    policy = params.get("policy")
    try:
        from core.settings.normalizers import normalize_compaction_policy

        normalized = normalize_compaction_policy(policy) if policy is not None else None
        await require_user_managed_session(state, address)
        agent = await state.runtime.agent_resolver.resolve_agent_async(
            address.project_id, address.agent_id, require_model=False
        )
        chat_sessions = state.runtime.chat_sessions

        # The metadata mutation itself rejects a missing Session.
        def set_policy(metadata: JsonObject) -> None:
            if normalized is None:
                metadata.pop(COMPACTION_POLICY_META_KEY, None)
            else:
                metadata[COMPACTION_POLICY_META_KEY] = normalized

        def apply_policy() -> tuple[Any, JsonObject]:
            # Resolve the effective Policy first: unreadable Compaction settings
            # reject the request before the override is stored.
            effective = effective_compaction_policy(
                normalized,
                getattr(agent, "compaction_policy", None),
                state.runtime.storage.load_compaction_settings,
            )
            previous, _updated = chat_sessions.mutate_metadata_with_previous(address, set_policy)
            return previous.get(COMPACTION_POLICY_META_KEY), effective

        previous_override, effective = await chat_sessions.run_async(apply_policy)
    except StorageError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    publish_session_changed(state, address)
    if previous_override != normalized:
        _LOGGER.info(
            "Session compaction policy %s (agent=%s session=%s)",
            "set" if normalized is not None else "cleared",
            format_agent_address(address.agent_id, address.project_id),
            address.session_id,
        )
    return {
        "agent_id": format_agent_address(address.agent_id, address.project_id),
        "session_id": address.session_id,
        "override": normalized,
        "effective": effective,
        "source": "session" if normalized is not None else "agent_or_global",
    }


def _session_title_param(params: JsonObject) -> str:
    """Read the rename title: any string, empty allowed (an empty title clears).

    Unlike ``_required_string``/``_optional_string`` this accepts the empty
    string, which is the explicit "clear the title" signal; an absent field is
    treated the same way.
    """
    value = params.get("title", "")
    if not isinstance(value, str):
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "params.title must be a string")
    return value


def method_handlers() -> dict[str, RpcMethodHandler]:
    """Return the registered session RPC handlers."""
    return {
        "session.create": _create_session,
        "session.create_app_chat": _create_app_chat,
        "session.create_side_chat": _create_side_chat,
        "session.activity_list": _list_session_activity,
        "session.list": _list_sessions,
        "session.show": show_session,
        "session.project_groups": _list_session_project_groups,
        "session.get": _get_session,
        "session.change_stats": _session_change_stats,
        "session.mark_read": _mark_session_read,
        "session.notification_policy": _set_notification_policy,
        "session.notification_status": _notification_status,
        "session.fork": _fork_session,
        "session.delete": _delete_session,
        "session.rename": _rename_session,
        "session.set_pinned": _set_session_pinned,
        "session.set_compaction_policy": _set_session_compaction_policy,
        "session.set_agent_overrides": _set_session_agent_overrides,
        "session.set_fast_mode": _set_session_fast_mode,
        "session.set_execution": set_session_execution,
        "session.link_channel": _link_session_to_channel,
    }
