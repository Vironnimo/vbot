"""Chat History, timeline, Reflection and Sub-Agent read projections."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic
from typing import Any, cast

from core.agents.temporary import TemporaryAgent
from core.automation import LearningError
from core.automation.cron import CronServiceError
from core.chat import (
    ChatMessage,
    latest_session_context_usage,
)
from core.chat.file_mentions import resolve_mention_root
from core.chat.usage import with_context_window
from core.compaction import COMPACTION_POLICY_META_KEY, effective_compaction_policy
from core.computers.ssh import SshDirectory
from core.projects import (
    AgentResolutionError,
    Project,
    ProjectNotFoundError,
    RuntimeAgent,
    format_agent_address,
    resolve_skill_scope,
)
from core.runs import ChatRunManager, Run, RunNotFoundError
from core.sessions import (
    ChatSession,
    SessionAddress,
    SessionChatHistorySnapshot,
    TemporarySessionBinding,
    WorkingProjectChoice,
)
from core.skills import SkillRegistry
from core.subagents.links import descendants
from core.tools.shell import (
    COMMAND_STATUS_NOTE_MARKER,
    COMMAND_STATUS_TOOL_NAMES,
    background_command_statuses,
)
from core.utils.logging import get_logger
from core.utils.ssh_authority import ssh_work_scope
from core.utils.workers import BoundedWorkerPool, OwnerWorkerPools
from server.live._context import LIVE_OUTPUT_MASKER
from server.rpc._session_execution import (
    FILE_ACCESS_WORKERS,
    checked_project,
    is_ssh_operator,
    read_project_anchor,
    require_ssh_operator,
)
from server.rpc.error_mapping import _map_expected_error
from server.rpc.errors import (
    RPC_ERROR_INPUT_CONFLICT,
    RPC_ERROR_INVALID_REQUEST,
    RPC_ERROR_RUN_NOT_FOUND,
    RpcError,
)
from server.rpc.payloads import (
    _agent_context_window,
    _run_response,
    history_records,
)
from server.rpc.validation import (
    _optional_bool,
    _optional_positive_integer,
    _optional_string,
    _reject_unsupported,
    _required_agent_address,
    _required_session_address,
    _required_string,
    rpc_request_fields,
)

JsonObject = dict[str, Any]

MAX_CHAT_HISTORY_LIMIT = 500
_CHAT_RPC_WORKERS = OwnerWorkerPools[SessionAddress](name="chat-rpc", max_workers=4)
_LOGGER = get_logger("server.rpc.chat")


def _chat_skill_registry(
    runtime: Any, project_id: str | None, prompt_project: Project | None, agent: RuntimeAgent
) -> SkillRegistry:
    """Use the Run's live Skill sources for autocomplete and prompt preview."""
    skill_project_id, identity_agent_id = resolve_skill_scope(project_id, prompt_project, agent)
    registry: SkillRegistry = runtime.skills_for(skill_project_id, identity_agent_id)
    if project_id is not None and not isinstance(agent, TemporaryAgent):
        return registry.for_project_team()
    return registry


def _display_mention_root(root: Path | SshDirectory) -> str:
    """The working location returned by files.list and confirmed at submission."""
    return f"{root.host}:{root.path}" if isinstance(root, SshDirectory) else str(root)


@asynccontextmanager
async def _mention_root(
    state: Any,
    agent_id: str,
    project_id: str | None,
    *,
    session_id: str | None,
    working_project_id: WorkingProjectChoice,
    ssh_directory: SshDirectory | None,
) -> AsyncIterator[Path | SshDirectory | None]:
    """Bind Team reads to one checked Anchor, including the actual file operation."""
    operator = is_ssh_operator()
    with ssh_work_scope(operator):

        def resolve_root(project: Project | None) -> Path | SshDirectory | None:
            return resolve_mention_root(
                state.runtime,
                agent_id,
                project_id,
                session_id=session_id,
                working_project_id=working_project_id,
                ssh_directory=ssh_directory,
                project_snapshot=project,
            )

        project: Project | None
        team_workers = None
        if project_id is not None and not operator:
            team_workers = FILE_ACCESS_WORKERS.for_owner(("project", project_id))

            def resolve_team(identifier: str) -> tuple[Project, Path | SshDirectory | None]:
                project = read_project_anchor(state, identifier)
                if project is None:
                    raise ProjectNotFoundError(f"Project not found: {identifier}")
                # The outer request refuses SSH without touching its repository.
                return project, resolve_root(project) if project.ssh_directory is None else None

            team_project, root = await team_workers.run(resolve_team, project_id)
            if team_project.ssh_directory is not None:
                require_ssh_operator()
            project = team_project
        else:
            project = await checked_project(state, project_id)
            selected_ssh = ssh_directory or (project.ssh_directory if project is not None else None)
            owner = ("agent", agent_id)
            if selected_ssh is not None:
                owner = ("ssh", selected_ssh.host)
            elif project_id is not None:
                owner = ("project", project_id)
            elif isinstance(working_project_id, str):
                owner = ("project", working_project_id)
            root = await FILE_ACCESS_WORKERS.for_owner(owner).run(resolve_root, project)

        async def require_current() -> None:
            if (
                team_workers is not None
                and await checked_project(state, project_id, workers=team_workers) != project
            ):
                raise RpcError(
                    RPC_ERROR_INPUT_CONFLICT,
                    "The Project changed during the file read. Retry the request.",
                )

        if isinstance(root, SshDirectory):
            require_ssh_operator()
        await require_current()
        yield root
        await require_current()


@dataclass(frozen=True)
class _ChatHistoryProjection:
    messages: list[JsonObject]
    background_command_statuses: JsonObject
    context_usage: JsonObject | None
    timeline: JsonObject | None = None


@dataclass(frozen=True)
class _ChatHistoryRead:
    """One `chat.history` read: the snapshot and the Session facts the response adds.

    An ``unchanged`` snapshot omits reflection Runs and, by default, the Policy.
    ``context_window`` is the effective window of the route the Model of the
    Agent as the Session runs it resolves to, for a Context usage that records
    none (the Session has not answered since vBot started recording the window
    of the Model that answered).
    """

    history: SessionChatHistorySnapshot
    compaction_policy: JsonObject | None
    reflection_runs: list[JsonObject] | None
    context_window: int | None = None
    # The Sessions of the Session's Sub-Agents at every depth, each with the id
    # of the Session's own Sub-Agent above it; read for every page but a
    # ``before`` one.
    subagent_sessions: dict[SessionAddress, str] | None = None
    agent_name: str | None = None
    session_model: str | None = None
    binding: TemporarySessionBinding | None = None
    stored_policy: JsonObject | None = None


async def _chat_run_result(state: Any, params: JsonObject) -> JsonObject:
    """Read the exact completed Run, even when the Session has already continued."""
    _reject_unsupported(params, rpc_request_fields("chat.run_result"), "chat.run_result")
    address = _required_session_address(params)
    run_id = _required_string(params, "run_id")
    include_live = _optional_bool(params, "include_live", default=False)
    if include_live:
        try:
            retained = state.chat_runs.get(run_id)
        except RunNotFoundError:
            retained = None
        if (
            retained is not None
            and SessionAddress(retained.project_id, retained.agent_id, retained.session_id)
            == address
        ):
            return await _run_response(
                retained,
                final_message=retained.result if isinstance(retained.result, ChatMessage) else None,
                sse_url=f"/api/runs/{run_id}/events",
                file_delivery=state.file_delivery,
            )
    live_masker = LIVE_OUTPUT_MASKER.get()

    def read() -> JsonObject:
        session = state.runtime.chat_sessions.get(address)
        result = session.load_run_result(run_id=run_id)
        content = (result.assistant.content or "") if result and result.assistant else ""
        return {
            "run_id": run_id,
            "found": result is not None,
            "content": live_masker().guard_slice(content, -6000, len(content))
            if live_masker
            else content[-6000:],
            "truncated": len(content) > 6000,
            **(
                {
                    "status": result.summary.status,
                    "timing": result.summary.timing,
                    "model": result.latest_model,
                    "completion_reason": result.summary.completion_reason,
                }
                if include_live and result
                else {}
            ),
        }

    try:
        response: JsonObject = await state.runtime.chat_sessions.run_async(read)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return response


async def _chat_history(state: Any, params: JsonObject, *, timeline: bool = False) -> JsonObject:
    """Read one History page of a Session.

    Without ``before`` or ``after`` the response is the newest page with the
    Session's whole-Session facts, reflection Runs and Compaction Policy.
    Without ``session_id`` an Identity Agent's current Session is read; an
    Identity Agent without one (a new conversation, no Session yet) returns an
    empty page with ``session_id: null``. An
    ``after`` read appends to the caller's page (``incremental``); its
    ``background_command_statuses`` then cover only the appended records and
    every live background command of the Session, for the caller to merge (a
    ``running`` it holds that the read leaves out has ended), while
    ``background_commands_still_running`` is always the complete list. An
    ``after`` read with nothing appended returns an empty page without
    ``session_usage``, ``context_usage`` or, unless the timeline requests
    ``refresh_compaction_policy``, ``compaction_policy``. Its background fields report the live
    commands only. Every read but a ``before`` one lists in
    ``subagent_background_commands`` the background commands the Session's
    Sub-Agents still run at every depth, regardless of reply target (complete
    each time). A ``before`` page carries neither a background field nor the
    Compaction Policy.
    """
    method = "chat.timeline" if timeline else "chat.history"
    _reject_unsupported(params, rpc_request_fields(method), method)

    agent_id, project_id = _required_agent_address(params, "agent_id")
    session_id = _optional_string(params, "session_id")
    limit = _optional_positive_integer(params, "limit", max_value=MAX_CHAT_HISTORY_LIMIT)
    include_inherited = _optional_bool(params, "include_inherited", default=True)
    before = _optional_string(params, "before")
    include_summary_state = _optional_bool(params, "include_summary_state", default=True)
    if not include_summary_state and before is None:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, "include_summary_state=false requires before")
    after = _optional_string(params, "after")
    refresh_policy = _optional_bool(params, "refresh_compaction_policy", default=False)
    child_limit = params.get("child_limit") if timeline else None
    if child_limit is not None and (
        not isinstance(child_limit, int)
        or isinstance(child_limit, bool)
        or not 0 <= child_limit <= 200
    ):
        raise RpcError(
            RPC_ERROR_INVALID_REQUEST, "params.child_limit must be an integer from 0 to 200"
        )
    try:
        if session_id is None:
            # A project Session has no anchor-level current pointer (the config
            # agent carries none), so it must be named.
            if project_id is not None:
                raise RpcError(
                    RPC_ERROR_INVALID_REQUEST,
                    "params.session_id is required for a project agent address",
                )
            session_id = await state.runtime.chat_sessions.run_async(
                _current_session_id, state, agent_id
            )
            if session_id is None:
                empty_response = _empty_chat_history(agent_id)
                if timeline:
                    from server.timeline import project_timeline_history

                    return project_timeline_history(empty_response)
                return empty_response
        address = SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session_id)
        chat_runs: ChatRunManager = state.chat_runs
        while True:
            active_run_object = chat_runs.active_run(
                agent_id=agent_id, session_id=session_id, project_id=project_id
            )
            # Capture running reviews before the durable read. If one finishes
            # during that read, its persisted terminal status wins.
            active_reviews = (
                _active_reflection_runs(state) if before is None and after is None else None
            )
            # The Sub-Agent tree walk costs milliseconds for a large tree; skip it
            # when no other Session has a background command it could find.
            subagent_walk = (
                before is None
                and state.runtime.command_manager.has_unfinished_background(besides=address)
            )
            read: _ChatHistoryRead = await state.runtime.chat_sessions.run_async(
                _read_chat_history,
                state,
                address,
                limit=limit,
                before=before,
                after=after,
                active_reviews=active_reviews,
                subagent_walk=subagent_walk,
                complete_runs=timeline,
                refresh_policy=refresh_policy,
                include_inherited=include_inherited,
                include_summary_state=include_summary_state,
            )
            latest_run = chat_runs.active_run(
                agent_id=agent_id, session_id=session_id, project_id=project_id
            )
            if latest_run is active_run_object:
                break
        # Freeze the live projection at the same boundary as durable history.
        # A completion during projection must not turn an earlier page into idle history.
        live_timeline = None
        if timeline and active_run_object is not None and before is None:
            from server.timeline import capture_run_timeline

            live_timeline = capture_run_timeline(active_run_object)
        context_usage = (
            active_run_object.terminal_payload_extras.get("context_usage")
            if active_run_object is not None
            else None
        )
        active_run = (
            await _run_response(
                active_run_object,
                sse_url=f"/api/runs/{active_run_object.id}/events",
                include_events=not timeline,
                file_delivery=state.file_delivery,
            )
            if active_run_object is not None
            else None
        )
        history = read.history
        _name_automations(state, history.runs)
        workers = _CHAT_RPC_WORKERS.for_owner(address)

        async def project() -> _ChatHistoryProjection | None:
            if history.unchanged and not timeline:
                return None
            return await workers.run(
                _project_chat_history,
                history,
                file_delivery=state.file_delivery,
                timeline=timeline,
                active_snapshot=live_timeline,
                child_limit=child_limit,
                newest=before is None,
            )

        async def agent_facts() -> _ChatHistoryRead:
            if before is None and (not history.unchanged or refresh_policy):
                return await _with_session_agent(state, address, read, workers)
            return read

        async def learning_outcomes() -> list[JsonObject] | None:
            if read.reflection_runs is None:
                return None
            return await _with_learning_outcomes(
                state, address, read.reflection_runs, workers=workers
            )

        projection, read, reflection_runs = await asyncio.gather(
            project(), agent_facts(), learning_outcomes()
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    response: JsonObject = {
        "agent_id": agent_id,
        "session_id": session_id,
        "messages": [] if projection is None else projection.messages,
        "history_generation": history.generation_id,
        "runs": list(history.runs),
        "next_after": history.after_cursor,
        "incremental": history.incremental,
        "history_reset": after is not None and not history.incremental,
        "has_newer": history.has_newer,
        "has_more": history.page.has_more,
    }
    binding = read.binding
    if binding is not None and not binding.config.get("app_chat_profile"):
        response["owned_input"] = {
            "generation_id": history.generation_id,
            "writable": binding.generation_id == history.generation_id
            and is_ssh_operator()
            and await state.chat_loop.owned_chat_writable(binding),
        }
    if history.page.before_cursor is not None:
        response["next_before"] = history.page.before_cursor
    if include_summary_state and projection is not None and not history.unchanged:
        # Whole-session provider-reported token fields: the page above may be
        # a slice, but these always cover the full transcript.
        response["session_usage"] = history.session_usage
        response["run_usage"] = history.run_usage
        # Present (possibly null) whenever it was read; an absent field keeps
        # the caller's value.
        if not isinstance(context_usage, dict):
            context_usage = projection.context_usage
        if context_usage is not None and "context_window" not in context_usage:
            context_usage = with_context_window(context_usage, read.context_window)
        response["context_usage"] = context_usage
        if before is None:
            response["agent_name"] = read.agent_name
            response["session_model"] = read.session_model
            response["output_speed"] = history.output_speed
            response["output_latency"] = history.output_latency
    if before is None:
        statuses, processes = _current_command_statuses(
            state,
            address,
            {} if projection is None else projection.background_command_statuses,
        )
        response["background_command_statuses"] = statuses
        response["background_commands_still_running"] = list(processes)
        response["background_command_processes"] = processes
        response["subagent_background_commands"] = _subagent_background_commands(
            state, read.subagent_sessions or {}
        )
    if reflection_runs is not None:
        response["reflection_runs"] = reflection_runs
    if read.compaction_policy is not None:
        response["compaction_policy"] = read.compaction_policy
    if active_run is not None:
        response["active_run"] = active_run
    if timeline:
        assert projection is not None and projection.timeline is not None
        if active_run is not None and child_limit:
            active_run["timeline_url"] += f"?child_limit={child_limit}"
        response.update(projection.timeline)
        if before is None:
            retry = history.retry
            response["retry_run_id"] = (
                retry.run_id
                if retry is not None
                and active_run is None
                and is_ssh_operator()
                and state.runtime.trigger_service.can_retry_run(address, retry)
                else None
            )
    return response


async def _chat_timeline(state: Any, params: JsonObject) -> JsonObject:
    """Read authoritative semantic conversation elements and Session facts."""
    return await _chat_history(state, params, timeline=True)


async def _chat_timeline_children(state: Any, params: JsonObject) -> JsonObject:
    from server.timeline import timeline_children

    _reject_unsupported(
        params,
        rpc_request_fields("chat.timeline_children"),
        "chat.timeline_children",
    )
    address = _required_session_address(params)
    run_id = _required_string(params, "run_id")
    before = _required_string(params, "before")
    generation = _required_string(params, "history_generation")
    limit = _optional_positive_integer(params, "limit", max_value=200) or 100
    try:
        return await timeline_children(
            state,
            address,
            run_id,
            before,
            limit,
            generation,
        )
    except ValueError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc


async def _chat_tool_call(state: Any, params: JsonObject) -> JsonObject:
    """Read the complete arguments and result of one timeline Tool row."""
    from server.timeline import timeline_tool_call

    _reject_unsupported(
        params,
        rpc_request_fields("chat.tool_call"),
        "chat.tool_call",
    )
    address = _required_session_address(params)
    run_id = _required_string(params, "run_id")
    tool_id = _required_string(params, "tool_id")
    generation = _required_string(params, "history_generation")
    try:
        return await timeline_tool_call(state, address, run_id, tool_id, generation)
    except ValueError as exc:
        raise RpcError(RPC_ERROR_INVALID_REQUEST, str(exc)) from exc
    except Exception as exc:
        raise _map_expected_error(exc) from exc


def _read_chat_history(
    state: Any,
    address: SessionAddress,
    *,
    limit: int | None,
    before: str | None,
    after: str | None,
    active_reviews: list[Run] | None,
    subagent_walk: bool,
    complete_runs: bool = False,
    refresh_policy: bool = False,
    include_inherited: bool = True,
    include_summary_state: bool = True,
) -> _ChatHistoryRead:
    """Read one History page and the Session facts it carries in one Session-pool hop.

    *subagent_walk* reads the Sessions of the Session's Sub-Agents too.
    """
    session = state.runtime.chat_sessions.get(address)
    history = session.read_chat_history_snapshot(
        limit=limit,
        before=before,
        after=after,
        excluded_roles=("note", "history_edit"),
        complete_run_segment=True,
        complete_runs=complete_runs,
        include_inherited=include_inherited,
        include_summary_state=include_summary_state,
        background_tool_names=COMMAND_STATUS_TOOL_NAMES if before is None else (),
        background_note_marker=COMMAND_STATUS_NOTE_MARKER if before is None else None,
        skip_unchanged=True,
    )
    subagent_sessions = _subagent_sessions(state, address) if subagent_walk else None
    binding = state.runtime.chat_sessions.temporary_binding(address) if before is None else None
    if history.unchanged and not refresh_policy:
        return _ChatHistoryRead(
            history, None, None, subagent_sessions=subagent_sessions, binding=binding
        )
    return _ChatHistoryRead(
        history,
        None,
        None if active_reviews is None else _read_reflection_runs(state, session, active_reviews),
        subagent_sessions=subagent_sessions,
        binding=binding,
        stored_policy=state.runtime.chat_sessions.metadata_value(
            address, COMPACTION_POLICY_META_KEY
        )
        if before is None
        else None,
    )


async def _with_session_agent(
    state: Any, address: SessionAddress, read: _ChatHistoryRead, workers: BoundedWorkerPool
) -> _ChatHistoryRead:
    # A Team Agent can require repository or SSH I/O. Its resolver chooses the
    # workers for that Project without occupying the Session database's workers.
    agent = await _session_agent(state, address)
    sessions = state.runtime.chat_sessions
    if agent is None:
        binding = await sessions.run_async(
            sessions.temporary_agent_binding, address.project_id, address.agent_id
        )
        return (
            replace(
                read,
                agent_name=binding.config.get("name"),
                session_model=binding.config.get("model"),
            )
            if binding is not None
            else read
        )

    def project() -> _ChatHistoryRead:
        return replace(
            read,
            compaction_policy=_session_compaction_policy(state, read.stored_policy, agent),
            context_window=_agent_context_window(state, agent),
            agent_name=getattr(agent, "name", None),
            session_model=getattr(agent, "model", None),
        )

    return await workers.run(project)


def _subagent_sessions(state: Any, address: SessionAddress) -> dict[SessionAddress, str]:
    """The Sessions of *address*'s Sub-Agents at every depth, each with the id of
    *address*'s own Sub-Agent above it. Blocking: reads the Sub-Agent links.

    Stop all reaches every descendant even when a Sub-Agent replies to the user.
    """
    above: dict[SessionAddress, str] = {}
    # Breadth first: a Parent's Session is known before its children's.
    for link in descendants(state.runtime.chat_sessions, address):
        direct = link.id if link.parent == address else above.get(link.parent)
        if direct is not None:
            above[link.session] = direct
    return above


async def _session_agent(state: Any, address: SessionAddress) -> Any | None:
    """Return the Agent as the Session runs it, ``None`` when it no longer resolves.

    The Session's overrides and any temporary Agent binding apply. History
    remains readable when the owner no longer resolves, e.g. a removed Team
    member or a binding whose Project was removed.
    """
    try:
        return await state.runtime.agent_resolver.resolve_agent_async(
            address.project_id,
            address.agent_id,
            session_id=address.session_id,
            require_model=False,
            include_temporary=True,
        )
    except AgentResolutionError as exc:
        _LOGGER.debug(
            "Agent unavailable for history (agent=%s session=%s): %s",
            format_agent_address(address.agent_id, address.project_id),
            address.session_id,
            exc,
        )
        return None


def _session_compaction_policy(state: Any, session_policy: Any, agent: Any) -> JsonObject:
    """Return the Session's effective Compaction Policy (Session -> Agent -> global).

    Accessors use it to relate Current Context Usage to automatic Compaction.
    """
    return effective_compaction_policy(
        session_policy,
        getattr(agent, "compaction_policy", None),
        state.runtime.storage.load_compaction_settings,
    )


def _active_reflection_runs(state: Any) -> list[Run]:
    """Capture live reviews; the worker resolves their canonical source lineage."""
    chat_runs: ChatRunManager = state.chat_runs
    return [run for run in chat_runs.active_runs() if run.source_session_id]


def _read_reflection_runs(
    state: Any, session: ChatSession, active_reviews: list[Run]
) -> list[JsonObject]:
    reviews = (
        set(state.runtime.chat_sessions.review_forks(session.address, recursive=False))
        if active_reviews
        else set()
    )
    rows = {
        (run.project_id, run.agent_id, run.session_id, run.id): {
            "run_id": run.id,
            "session_id": run.session_id,
            "agent_id": run.agent_id,
            "project_id": run.project_id,
            "run_kind": run.run_kind.value,
            "status": "running",
            "started_at": run.created_at,
        }
        for run in active_reviews
        if SessionAddress(run.project_id, run.agent_id, run.session_id) in reviews
    }
    rows.update(
        {
            (row["project_id"], row["agent_id"], row["session_id"], row["run_id"]): row
            for row in session.reflection_runs()
        }
    )
    return list(rows.values())


async def _with_learning_outcomes(
    state: Any,
    address: SessionAddress,
    rows: list[JsonObject],
    *,
    workers: BoundedWorkerPool | None = None,
) -> list[JsonObject]:
    """Read changes from each review's original Identity Agent, including after a source move."""
    by_agent: dict[str, list[str]] = {}
    for row in rows:
        if row.get("status") != "running" and row.get("project_id") is None:
            by_agent.setdefault(str(row["agent_id"]), []).append(str(row["run_id"]))
    outcomes: dict[tuple[str, str], JsonObject] = {}
    pool = workers if workers is not None else _CHAT_RPC_WORKERS.for_owner(address)
    for agent_id, run_ids in by_agent.items():
        try:
            summaries = await pool.run(state.runtime.learning_changes.summaries, agent_id, run_ids)
        except LearningError as exc:
            _LOGGER.warning(
                "Review outcomes unavailable (agent=%s session=%s): %s",
                agent_id,
                address.session_id,
                exc,
            )
            continue
        outcomes.update(
            {(agent_id, run_id): summary.to_dict() for run_id, summary in summaries.items()}
        )
    return [
        {**row, "outcome": outcome}
        if (outcome := outcomes.get((str(row["agent_id"]), str(row["run_id"])))) is not None
        else row
        for row in rows
    ]


async def _chat_reflections(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("chat.reflections"), "chat.reflections")
    address = _required_session_address(params)
    # Capture running reviews before the durable read. If one finishes during
    # that read, its persisted terminal status wins over the active snapshot.
    active_reviews = _active_reflection_runs(state)

    def read() -> list[JsonObject]:
        session = state.runtime.chat_sessions.get(address)
        return _read_reflection_runs(state, session, active_reviews)

    try:
        rows = await state.runtime.chat_sessions.run_async(read)
        return {"reflection_runs": await _with_learning_outcomes(state, address, rows)}
    except Exception as exc:
        raise _map_expected_error(exc) from exc


def _current_command_statuses(
    state: Any, address: SessionAddress, statuses: JsonObject
) -> tuple[JsonObject, dict[str, JsonObject]]:
    """The folded statuses made current, and remaining processes by command id.

    Every background command of the Session that the command manager knows
    reports its current status, also one whose hand-off result is not saved
    yet (its Tool batch still runs). A recorded ``running`` that is not one of
    them has no status: the command ended without a delivered result (vBot
    restarted), or it belongs to another Session. Inherited records are
    excluded before folding. The list names the Session's
    commands whose shell exited while processes they started still run, with
    their current process descriptions.
    """
    live = state.runtime.command_manager.commands([address])
    current: JsonObject = {
        command_id: status for command_id, status in statuses.items() if status != "running"
    }
    for report in live:
        current[report.command_id] = report.status
    return current, {
        report.command_id: {
            "processes": [
                f"{process.name} (pid {process.pid})" for process in report.still_running
            ],
            "observed_at": monotonic(),
        }
        for report in live
        if report.still_running
    }


def _subagent_background_commands(
    state: Any, sessions: dict[SessionAddress, str]
) -> list[JsonObject]:
    """The background commands that still run in the Sessions of *sessions*.

    Running ones, and ended ones whose processes still run: what the Session's
    Stop all would stop below it. Each names the Session's own Sub-Agent
    above the Session that runs it, so the caller can show it on that
    Sub-Agent's row and follow its live status by its Session.
    """
    if not sessions:
        return []
    return [
        {
            "subagent_id": sessions[report.owner],
            "session_id": report.owner.session_id,
            "command_id": report.command_id,
            "label": report.label,
        }
        for report in state.runtime.command_manager.commands(sessions.keys())
        if not report.finished
    ]


def _project_chat_history(
    history: SessionChatHistorySnapshot,
    *,
    file_delivery: Any,
    timeline: bool,
    active_snapshot: JsonObject | None,
    child_limit: int | None,
    newest: bool,
) -> _ChatHistoryProjection:
    from server.timeline import project_timeline_history

    page = history.page
    messages = history_records(page, file_delivery=file_delivery, defer_files=bool(child_limit))
    # The first User message of a Run an Automation started is its prompt.
    automations = {run["run_id"]: run["automation"] for run in history.runs if "automation" in run}
    for message in messages:
        if message.get("role") == "user" and message.get("history_run_id") in automations:
            message["automation"] = automations.pop(message["history_run_id"])
    semantic = None
    if timeline:
        semantic = project_timeline_history(
            {"messages": messages, "runs": list(history.runs), "incremental": history.incremental},
            active_snapshot,
            child_limit,
            fork_point=page.fork_point,
            context_messages=history.context_messages if newest else (),
            file_delivery=file_delivery,
        )
    return _ChatHistoryProjection(
        timeline=semantic,
        messages=semantic["messages"] if semantic is not None else messages,
        background_command_statuses=background_command_statuses(history.background_records),
        context_usage=None
        if history.unchanged
        else latest_session_context_usage(list(history.context_messages)),
    )


def _name_automations(state: Any, runs: Iterable[JsonObject]) -> None:
    """Resolve Automation names on the loop before the worker folds their prompts."""
    for run in runs:
        automation = run.get("automation")
        if automation is None:
            continue
        try:
            service = state.runtime.cron_service
            job = (
                service.tasks.history_job(automation["id"])
                if automation["kind"] == "task_input"
                else service.get_job(automation["id"])
            )
            automation.update(name=job.name, id=job.id)
        except CronServiceError:
            continue


def _current_session_id(state: Any, agent_id: str) -> str | None:
    """An Identity Agent's History defaults to its current Session, if it has one."""
    return cast(str, state.runtime.agents.get(agent_id).current_session_id) or None


def _empty_chat_history(agent_id: str) -> JsonObject:
    """The History page of a new conversation, whose Session does not exist yet."""
    return {
        "agent_id": agent_id,
        "session_id": None,
        "messages": [],
        "history_generation": None,
        "runs": [],
        "next_after": None,
        "incremental": False,
        "history_reset": False,
        "has_newer": False,
        "has_more": False,
        "output_speed": None,
        "output_latency": None,
    }


async def _subagent_inspect(state: Any, params: JsonObject) -> JsonObject:
    _reject_unsupported(params, rpc_request_fields("subagent.inspect"), "subagent.inspect")
    work_id = _required_string(params, "id")
    address = _required_session_address(params)
    try:
        inspection = await state.runtime.subagents.inspect(
            address.agent_id,
            address.session_id,
            work_id,
            project_id=address.project_id,
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    if inspection is None:
        raise RpcError(RPC_ERROR_RUN_NOT_FOUND, f"sub-agent work not found: {work_id}")
    return cast(JsonObject, inspection)


async def _subagent_tree(state: Any, params: JsonObject) -> JsonObject:
    """List one Session's Sub-Agents at every depth, breadth first, as they are now.

    Each entry names its Session (``agent_id`` as a qualified Agent address,
    ``session_id``) and the ``parent_id`` of the Sub-Agent it works for,
    ``None`` for a direct Sub-Agent of the Session.
    """
    _reject_unsupported(params, rpc_request_fields("subagent.tree"), "subagent.tree")
    address = _required_session_address(params)
    try:
        subagents = await state.runtime.subagents.subagents(address)
    except Exception as exc:
        raise _map_expected_error(exc) from exc
    return {
        "subagents": [
            {
                "id": subagent.id,
                "title": subagent.title,
                "agent_id": subagent.agent_id,
                "session_id": subagent.session.session_id,
                "parent_id": subagent.parent_id,
                "status": subagent.status,
                "generation_id": subagent.generation_id,
                "run_id": subagent.run_id,
                "item_id": subagent.item_id,
            }
            for subagent in subagents
        ]
    }


async def _chat_work(state: Any, params: JsonObject) -> JsonObject:
    """Current stoppable work of the complete Session subtree, without History."""
    _reject_unsupported(params, rpc_request_fields("chat.work"), "chat.work")
    address = _required_session_address(params)
    try:
        return cast(
            JsonObject,
            await state.runtime.subagents.work_snapshot(address, include_entries=True),
        )
    except Exception as exc:
        raise _map_expected_error(exc) from exc
