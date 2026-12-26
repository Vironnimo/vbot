"""Session pages, Project groups, compact rows and list cursors."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Any, cast

from core.activity import IDLE
from core.agents import BUILTIN_AGENT_IDS
from core.compaction import COMPACTION_POLICY_META_KEY, effective_compaction_policy
from core.projects import (
    AgentResolutionError,
    ProjectNotFoundError,
    format_agent_address,
)
from core.projects.projects import SshProjectAccessError
from core.sessions import (
    SessionAddress,
    SessionListCursor,
    SessionListFilters,
    SessionListPage,
    SessionProjectGrouping,
)
from core.utils.ssh_authority import ssh_work_allowed, ssh_work_scope
from core.utils.timestamps import format_canonical_timestamp, is_canonical_timestamp
from server.rpc._session_reads import resolve_session
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import (
    RPC_ERROR_INVALID_REQUEST,
    RpcError,
)
from server.rpc.event_bridge import (
    session_activity_service,
    waiting_for_payload,
)
from server.rpc.payloads import _global_compaction_policy_loader
from server.rpc.validation import (
    _optional_bool,
    _optional_positive_integer,
    _optional_string,
    _reject_unsupported,
    _required_agent_address,
    _required_string,
    _validate_string_list,
    rpc_request_fields,
)

JsonObject = dict[str, Any]

SESSION_LIST_DEFAULT_LIMIT = 100

SESSION_LIST_MAX_LIMIT = 100

SESSION_LIST_MAX_AGENT_BATCH = 100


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
