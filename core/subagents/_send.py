"""Send to an existing child and gate execution on committed Session settings."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast

from core.database import DatabaseUnavailableError
from core.projects import (
    ProjectNotFoundError,
    WorkingProjectMissingError,
)
from core.projects.projects import SshProjectAccessError
from core.runs import (
    ActiveRunError,
    Run,
    RunError,
    RunNotFoundError,
)
from core.sessions import (
    SessionAddress,
    SessionNotFoundError,
    TemporarySessionBinding,
)
from core.subagents._constants import (
    SUBAGENT_CHOOSE_RECIPIENT_TEXT,
    SUBAGENT_NOT_DIRECT_CHILD_MESSAGE_TEMPLATE,
    SUBAGENT_NOT_DIRECT_CHILD_STOP_TEMPLATE,
    SUBAGENT_NOT_FOUND_MESSAGE_TEMPLATE,
    SUBAGENT_SEND_NOT_DELIVERED,
    SUBAGENT_SEND_QUEUED_NOTE,
    SUBAGENT_SEND_SETTINGS_SAVED,
    SUBAGENT_SEND_START_REFUSED,
    SUBAGENT_SEND_STARTED_NOTE,
    SUBAGENT_SEND_STEERED_NOTE,
    SUBAGENT_SEND_STORAGE_UNAVAILABLE,
    SUBAGENT_SEND_WITHDRAWN,
    SUBAGENT_SEND_WITHOUT_CONTENT_MESSAGE_TEMPLATE,
    SUBAGENT_SEND_WITHOUT_ID_MESSAGE_TEMPLATE,
    SUBAGENT_SESSION_PROJECT_MISSING_MESSAGE_TEMPLATE,
    SUBAGENT_SESSION_STARTED_EVENT,
    SUBAGENT_START_FIRST_TEXT,
)
from core.subagents._delegation import (
    _admission,
    _caller,
    _emit,
    _event_data,
    _load_subagent_settings,
    _narrow_session_execution,
    _parse_session_overrides,
    _public_identity,
    _validate_continued_session,
)
from core.subagents._interpretation import (
    has_message,
    optional_text,
    yours_text,
)
from core.subagents.forwarding import is_working
from core.subagents.links import (
    SubAgentLink,
    ancestors,
    children,
    find_link,
    read_link,
)
from core.tools.background_tasks import BACKGROUND_TASKS_TOOL_NAME
from core.tools.tools import (
    JsonObject,
    ToolContext,
    tool_failure,
    tool_success,
)
from core.utils.workers import finish_despite_cancel

if TYPE_CHECKING:
    from core.subagents.subagents import SubAgentCoordinator


async def send_call(
    coordinator: SubAgentCoordinator, context: ToolContext, arguments: JsonObject
) -> JsonObject:
    sessions = coordinator._runtime.chat_sessions
    subagent_id = optional_text(arguments, "id")
    if subagent_id is None:
        own = await sessions.run_async(children, sessions, _caller(context))
        return tool_failure(
            "invalid_arguments",
            SUBAGENT_SEND_WITHOUT_ID_MESSAGE_TEMPLATE.format(
                yours=yours_text(own),
                next_step=(SUBAGENT_CHOOSE_RECIPIENT_TEXT if own else SUBAGENT_START_FIRST_TEXT),
            ),
        )
    link = await sessions.run_async(find_link, sessions, subagent_id)
    return await send(coordinator, context, arguments, subagent_id, link)


async def send(
    coordinator: SubAgentCoordinator,
    context: ToolContext,
    arguments: JsonObject,
    subagent_id: str,
    link: SubAgentLink | None,
) -> JsonObject:
    runtime, caller = coordinator._runtime, _caller(context)
    sessions = runtime.chat_sessions
    chain = await sessions.run_async(ancestors, sessions, link.session) if link is not None else []
    if link is None or caller not in chain:
        own = await sessions.run_async(children, sessions, caller)
        return _not_found(subagent_id, own)
    if link.parent != caller:
        parent_link = await sessions.run_async(read_link, sessions, link.parent)
        or_stop = (
            SUBAGENT_NOT_DIRECT_CHILD_STOP_TEMPLATE.format(id=link.id)
            if context.can_call(BACKGROUND_TASKS_TOOL_NAME)
            else ""
        )
        return tool_failure(
            "subagent_not_direct",
            SUBAGENT_NOT_DIRECT_CHILD_MESSAGE_TEMPLATE.format(
                id=link.id,
                parent_id=parent_link.id if parent_link is not None else "?",
                or_stop=or_stop,
            ),
        )
    if not has_message(arguments):
        return tool_failure(
            "invalid_arguments",
            SUBAGENT_SEND_WITHOUT_CONTENT_MESSAGE_TEMPLATE.format(id=link.id),
        )
    address = link.session
    async with runtime.chat_run_manager.prepare_admission(
        address.agent_id, project_id=address.project_id, session_id=address.session_id
    ) as preparation:
        try:
            session = await sessions.get_async(address)
        except SessionNotFoundError:
            return _not_found(subagent_id, await sessions.run_async(children, sessions, caller))
        generation_id = session.generation_id
        assert generation_id is not None  # get_async returns a generation-bound handle.
        if generation_id != link.generation_id:
            return _not_found(subagent_id, await sessions.run_async(children, sessions, caller))
        overrides = _parse_session_overrides(arguments)
        temporary_parent = await coordinator._temporary_parent(
            context, address.agent_id, address.project_id
        )
        try:
            working_project_id = await runtime.agent_resolver.session_working_project_async(address)
        except WorkingProjectMissingError as error:
            return _missing_project(link.id, error.project_id)
        await preparation.bind_working_project(working_project_id)
        try:
            directory = await sessions.run_async(
                runtime.agent_resolver.session_ssh_directory, address
            )
        except SshProjectAccessError:
            return _send_location_refusal(link.id)
        except SessionNotFoundError:
            return _not_found(subagent_id, await sessions.run_async(children, sessions, caller))
        except WorkingProjectMissingError as error:
            return _missing_project(link.id, error.project_id)
        except ProjectNotFoundError:
            return _missing_project(link.id, working_project_id or address.project_id or "")
        if directory != context.ssh_directory:
            return _send_location_refusal(link.id)
        if directory is not None:
            context.permissions.require_ssh_access()
        failure = await _validate_continued_session(
            coordinator, context, link, model=overrides.get("model"), allow_ssh=directory or False
        )
        if failure is not None:
            return failure
        steerable = context.execution_owner is None and temporary_parent is None
        # Child Tool rounds can themselves need coordinator admission. Wait for
        # their Session before taking the coordinator lock or protecting delivery.
        async with sessions.write_lock(address), coordinator._admission_lock:
            if not is_working(runtime, link):
                refusal = await coordinator._limit_refusal(
                    caller,
                    await sessions.run_async(_load_subagent_settings, runtime),
                    idle_id=link.id,
                    can_stop=context.can_call(BACKGROUND_TASKS_TOOL_NAME),
                )
                if refusal is not None:
                    return refusal
            if context.is_cancelled():
                return tool_failure(
                    "run_cancelled", "Your Run was cancelled before the message was sent."
                )
            # Past this check the message is sent even when the calling Run is
            # cancelled meanwhile, and the Parent receives the result, so it
            # never sends the same message a second time.
            result = await finish_despite_cancel(
                _deliver_send(
                    coordinator,
                    context,
                    link.id,
                    address,
                    cast(str, arguments["content"]),
                    overrides=overrides,
                    temporary_parent=temporary_parent,
                    working_project_id=working_project_id,
                    steerable=steerable,
                    generation_id=generation_id,
                )
            )

        if result["ok"]:
            await finish_despite_cancel(
                _announce_send(coordinator, context, link, result["data"]["status"])
            )
        return result


async def _deliver_send(
    coordinator: SubAgentCoordinator,
    context: ToolContext,
    subagent_id: str,
    address: SessionAddress,
    content: str,
    *,
    overrides: dict[str, str],
    temporary_parent: TemporarySessionBinding | None,
    working_project_id: str | None,
    steerable: bool,
    generation_id: str,
) -> JsonObject:
    """Admit *content* before storing overrides or letting Chat consume it."""
    runtime = coordinator._runtime
    sessions = runtime.chat_sessions
    manager = runtime.chat_run_manager
    current_link = await sessions.run_async(read_link, sessions, address, strict=True)
    if (
        current_link is None
        or current_link.generation_id != generation_id
        or current_link.id != subagent_id
        or current_link.parent != _caller(context)
    ):
        return _not_found(
            subagent_id, await sessions.run_async(children, sessions, _caller(context))
        )
    executor = runtime.chat_loop.run_executor(
        content, parent_agent_input=True, temporary_parent_binding=temporary_parent
    )
    prepared = asyncio.Event()
    preparation_error: BaseException | None = None

    async def execute_prepared(run: Run) -> Any:
        await prepared.wait()
        if preparation_error is not None:
            raise preparation_error
        return await executor(run)

    item = await manager.enqueue(
        address,
        execute_prepared,
        display_content=content,
        admission=_admission(
            runtime,
            context,
            subagent_id,
            working_project_id,
            expected_session_generation_id=generation_id,
        ),
    )

    started = False

    async def confirm_start(*, settings_saved: bool) -> JsonObject | None:
        nonlocal started
        if started or not item.future.done():
            return None
        if item.future.cancelled():
            return _delivery_failure(SUBAGENT_SEND_WITHDRAWN, settings_saved=settings_saved)
        run = None
        try:
            run = item.future.result()
            await run.wait_admitted()
        except Exception as error:
            # The calling Tool reports the refusal while we still hold admission.
            # A separate failure notice would wake the Parent for the same refusal.
            if run is not None:
                coordinator._forwarding.silence(run.id)
            if not isinstance(error, (DatabaseUnavailableError, RunError)):
                raise
            retryable = isinstance(error, DatabaseUnavailableError)
            return _delivery_failure(
                SUBAGENT_SEND_STORAGE_UNAVAILABLE if retryable else SUBAGENT_SEND_START_REFUSED,
                settings_saved=settings_saved,
                retryable=retryable,
            )
        started = True
        return None

    try:
        # An idle Session installs a Run before its durable admission. A refusal
        # must not change the child's settings. A queued send can start later.
        if refusal := await confirm_start(settings_saved=False):
            return refusal
        if overrides:
            await sessions.run_async(
                runtime.agent_resolver.update_session_overrides, address, overrides
            )
        # The Parent's boundary now narrows the stored one: a Parent whose
        # rules were tightened since the spawn passes that on.
        ceiling = context.permissions.ceiling(source="parent")
        if ceiling is not None:
            await sessions.run_async(runtime.agent_resolver.join_session_ceiling, address, ceiling)
        await sessions.run_async(_narrow_session_execution, runtime, address, context.execution)
        # If the Queue drained during the writes, report any failure together
        # with the accepted settings. A rollback could widen the child's access.
        if refusal := await confirm_start(settings_saved=True):
            return refusal
        # Queued input cannot be steered before its settings commit;
        # an idle or drained Run waits at the executor gate instead.
        if not item.withdrawn and not item.steering:
            # Steering needs Chat's captured request, not the admission
            # gate. Already-started Runs retain the gate closure.
            item.executor = executor
            item.steerable = steerable
    except BaseException as error:
        preparation_error = error
        manager.remove_queued(
            address.agent_id,
            address.session_id,
            item.item_id,
            project_id=address.project_id,
        )
        raise
    finally:
        prepared.set()
    status, note = "queued", SUBAGENT_SEND_QUEUED_NOTE
    if started:
        status, note = "started", SUBAGENT_SEND_STARTED_NOTE
    elif steerable:
        try:
            manager.steer_queued(
                address.agent_id,
                address.session_id,
                item.item_id,
                project_id=address.project_id,
            )
        except ActiveRunError, RunNotFoundError:
            pass
        else:
            status, note = "steered", SUBAGENT_SEND_STEERED_NOTE
    result = _public_identity(subagent_id, address)
    result["status"] = status
    result["note"] = note
    return tool_success(result)


async def _announce_send(
    coordinator: SubAgentCoordinator,
    context: ToolContext,
    link: SubAgentLink,
    status: str,
) -> None:
    activity = await coordinator._activities.ensure(
        link.session,
        link.generation_id,
        parent=link.parent,
        parent_generation_id=link.parent_generation_id,
    )
    await _emit(
        context,
        SUBAGENT_SESSION_STARTED_EVENT,
        _event_data(
            link.id,
            link.session,
            status="running" if status != "queued" else "queued",
            activity_file=activity.path.as_posix() if activity is not None else None,
        ),
    )


def _delivery_failure(detail: str, *, settings_saved: bool, retryable: bool = False) -> JsonObject:
    parts = [SUBAGENT_SEND_NOT_DELIVERED]
    if settings_saved:
        parts.append(SUBAGENT_SEND_SETTINGS_SAVED)
    parts.append(detail)
    return tool_failure("delivery_unavailable", " ".join(parts), retryable=retryable)


def _missing_project(subagent_id: str, project_id: str) -> JsonObject:
    return tool_failure(
        "project_not_found",
        SUBAGENT_SESSION_PROJECT_MISSING_MESSAGE_TEMPLATE.format(
            id=subagent_id, project_id=project_id
        ),
        retryable=False,
    )


def _send_location_refusal(subagent_id: str) -> JsonObject:
    return tool_failure(
        "computer_not_allowed",
        "Nothing was sent. This Session cannot use the working directory of "
        f"Sub-Agent {subagent_id}. Tell the user the message did not reach it.",
        retryable=False,
    )


def _not_found(subagent_id: str, own: list[SubAgentLink]) -> JsonObject:
    message = SUBAGENT_NOT_FOUND_MESSAGE_TEMPLATE.format(id=subagent_id, yours=yours_text(own))
    return tool_failure("subagent_not_found", message.rstrip())
