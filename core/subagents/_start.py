"""Resolve and admit a new child Session, including first-Run rollback."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any, cast

from core.projects import (
    ProjectNotFoundError,
    format_agent_address,
)
from core.projects.projects import SshProjectAccessError
from core.runs import Run
from core.secrets.agent_secrets import SecretUseError
from core.sessions import (
    SessionAddress,
    TemporarySessionBinding,
)
from core.subagents._constants import (
    SUBAGENT_ACTIVITY_NOTE_TEMPLATE,
    SUBAGENT_BACKGROUND_IGNORED_NOTE,
    SUBAGENT_DEPTH_LIMIT_MESSAGE_TEMPLATE,
    SUBAGENT_GENERIC_TARGET_NOTE_TEMPLATE,
    SUBAGENT_IGNORED_LABEL_NOTE_TEMPLATE,
    SUBAGENT_MISSING_DESCRIPTION_MESSAGE,
    SUBAGENT_MISSING_TASK_LIST_TEXT,
    SUBAGENT_MISSING_TASK_MESSAGE,
    SUBAGENT_SECRETS_NOTE_TEMPLATE,
    SUBAGENT_SESSION_NOT_SUBAGENT_MESSAGE_TEMPLATE,
    SUBAGENT_SESSION_STARTED_EVENT,
    SUBAGENT_STAND_IN_SESSION_NOTE_TEMPLATE,
    SUBAGENT_STARTED_NOTE,
    SUBAGENT_TARGET_NOT_ALLOWED_MESSAGE_TEMPLATE,
    SUBAGENT_TARGET_UNCONFIRMED_MESSAGE_TEMPLATE,
)
from core.subagents._delegation import (
    _admission,
    _caller,
    _child_working_project,
    _emit,
    _event_data,
    _load_subagent_settings,
    _nesting_limit_reached,
    _open_subagent_session,
    _parse_session_overrides,
    _public_identity,
    _remove_unstarted_session,
    _resolve_target_address,
    _session_title,
    _target_binding,
    _target_is_allowed,
    _validate_target_agent,
)
from core.subagents._interpretation import (
    SUBAGENT_ID_PATTERN,
    has_text,
    is_generic_target,
    optional_text,
    quoted,
    reads_as_new_session,
    target_choices,
    yours_text,
)
from core.subagents._send import send
from core.subagents.links import (
    children,
    find_link,
)
from core.tools.background_tasks import BACKGROUND_TASKS_TOOL_NAME
from core.tools.secrets import SECRET_USE_HINT, secret_line
from core.tools.tools import (
    JsonObject,
    ToolContext,
    tool_failure,
    tool_success,
)
from core.utils.ids import new_id
from core.utils.logging import get_logger
from core.utils.workers import finish_despite_cancel, settle_before_cancelling

if TYPE_CHECKING:
    from core.subagents.subagents import SubAgentCoordinator


_LOGGER = get_logger("subagents")


def _passed_secret_names(value: Any) -> list[str] | JsonObject:
    """The Secret names a ``run`` passes: a list, or one comma-separated string."""
    if value is None or value == "" or value == []:
        return []
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return tool_failure(
            "invalid_arguments",
            'Nothing was started. secrets takes Secret names, such as ["GITHUB"].',
        )
    return [item.strip() for item in value if item.strip()]


async def start(
    coordinator: SubAgentCoordinator, context: ToolContext, arguments: JsonObject
) -> JsonObject:
    runtime, caller = coordinator._runtime, _caller(context)
    sessions = runtime.chat_sessions
    notes: list[str] = []

    subagent_id = optional_text(arguments, "id")
    if subagent_id is not None:
        link = await sessions.run_async(find_link, sessions, subagent_id)
        if link is not None or SUBAGENT_ID_PATTERN.fullmatch(subagent_id):
            return await send(coordinator, context, arguments, subagent_id, link)
        notes.append(SUBAGENT_IGNORED_LABEL_NOTE_TEMPLATE.format(label=quoted(subagent_id)))

    session_id = optional_text(arguments, "session_id")
    if session_id is not None:
        if not reads_as_new_session(session_id):
            own = await sessions.run_async(children, sessions, caller)
            return tool_failure(
                "invalid_arguments",
                SUBAGENT_SESSION_NOT_SUBAGENT_MESSAGE_TEMPLATE.format(
                    session_id=quoted(session_id), yours=yours_text(own)
                ),
            )
        notes.append(SUBAGENT_STAND_IN_SESSION_NOTE_TEMPLATE.format(session_id=quoted(session_id)))

    if not has_text(arguments, "content"):
        message = SUBAGENT_MISSING_TASK_MESSAGE
        if context.can_call(BACKGROUND_TASKS_TOOL_NAME):
            message += SUBAGENT_MISSING_TASK_LIST_TEXT
        return tool_failure("invalid_arguments", message)
    description = optional_text(arguments, "description")
    if description is None:
        return tool_failure("invalid_arguments", SUBAGENT_MISSING_DESCRIPTION_MESSAGE)

    if context.ssh_directory is not None:
        context.permissions.require_ssh_access()
    passed = _passed_secret_names(arguments.get("secrets"))
    if isinstance(passed, dict):
        return passed
    if passed:
        if coordinator._secrets is None:
            return tool_failure(
                "secret_unavailable", "Nothing was started. Secrets are not available here."
            )
        try:
            coordinator._secrets.passable(
                SessionAddress(context.project_id, context.agent_id, context.session_id),
                passed,
                passed_only=context.subagent_session,
            )
        except SecretUseError as unavailable:
            return tool_failure("secret_unavailable", f"Nothing was started. {unavailable}")
    if arguments.get("background") is False:
        notes.append(SUBAGENT_BACKGROUND_IGNORED_NOTE)
    agent_address = optional_text(arguments, "agent_id")
    if agent_address is not None:
        generic = await sessions.run_async(is_generic_target, runtime, context, agent_address)
        if generic is None:
            return tool_failure(
                "agent_unavailable",
                SUBAGENT_TARGET_UNCONFIRMED_MESSAGE_TEMPLATE.format(name=quoted(agent_address)),
                retryable=True,
            )
        if generic:
            notes.append(SUBAGENT_GENERIC_TARGET_NOTE_TEMPLATE.format(name=quoted(agent_address)))
            agent_address = None
    target_agent_id, target_project_id = _resolve_target_address(
        agent_address or context.agent_id, context.project_id
    )
    target_address = agent_address or format_agent_address(target_agent_id, target_project_id)
    overrides = _parse_session_overrides(arguments)
    if not await sessions.run_async(
        _target_is_allowed, runtime, context, target_agent_id, target_project_id
    ):
        choices = await sessions.run_async(target_choices, runtime, context)
        return tool_failure(
            "agent_not_allowed",
            SUBAGENT_TARGET_NOT_ALLOWED_MESSAGE_TEMPLATE.format(
                target=target_address, choices=choices
            ),
        )
    async with runtime.chat_run_manager.prepare_admission(
        target_agent_id, project_id=target_project_id
    ) as preparation:
        await preparation.bind_working_project(_child_working_project(context, target_project_id))
        if target_project_id is not None:
            try:
                project = await sessions.run_async(runtime.projects.get, target_project_id)
            except SshProjectAccessError:
                return _start_location_refusal(target_address)
            except ProjectNotFoundError:
                return tool_failure(
                    "project_not_found", f"Project {target_project_id!r} was not found."
                )
            if project.ssh_directory != context.ssh_directory:
                return _start_location_refusal(target_address)
        temporary_parent = await coordinator._temporary_parent(
            context, target_agent_id, target_project_id
        )
        failure = await _validate_target_agent(
            coordinator,
            target_agent_id,
            target_project_id,
            model=overrides.get("model"),
            temporary_parent_binding=temporary_parent,
            caller=context,
            overrides=overrides,
        )
        if failure is not None:
            error = failure["error"]
            if error["code"] in {"agent_not_found", "project_not_found"}:
                reason = str(error["message"]).rstrip(".")
                choices = await sessions.run_async(target_choices, runtime, context)
                return tool_failure(
                    error["code"],
                    f"Nothing was started. {reason}. {choices}",
                )
            return failure

        # Chat leaves the Tool out of the Tool list of a Session at the nesting
        # limit (``subagent_tool_usable``); this refusal stays the safety net.
        def current_limits() -> tuple[int | None, dict[str, int] | None]:
            depth_limit = _nesting_limit_reached(runtime, caller)
            if depth_limit is not None:
                return depth_limit, None
            return None, _load_subagent_settings(runtime)

        depth_limit, settings = await sessions.run_async(current_limits)
        if depth_limit is not None:
            return tool_failure(
                "subagent_depth_exceeded",
                SUBAGENT_DEPTH_LIMIT_MESSAGE_TEMPLATE.format(limit=depth_limit),
            )
        assert settings is not None

        def requires_placement_guard() -> bool:
            binding = _target_binding(runtime, context, target_agent_id, target_project_id)
            requires_guard = (
                context.project_id is None
                and target_project_id is None
                and runtime.agents.placement_requires_guard(context.agent_id, target_agent_id)
            )
            return binding is not None or requires_guard

        def recheck_placement() -> bool:
            allowed = _target_is_allowed(runtime, context, target_agent_id, target_project_id)
            binding = _target_binding(runtime, context, target_agent_id, target_project_id)
            return allowed and (
                binding is None
                or runtime.agents.delegation_target_allowed(target_agent_id, binding)
            )

        # Session archive holds the reference lock while waiting for a Session
        # write lock. Forwarding can hold that write lock while awaiting admission,
        # so a start must never wait for references under the admission lock.
        async with AsyncExitStack() as lifecycle:
            if await sessions.run_async(requires_placement_guard):
                # Agent create/rename/archive/restore hold this same lock. Keep
                # the identity check and Run admission together; afterwards an
                # active Run itself prevents replacing its Agent.
                await lifecycle.enter_async_context(runtime.automation_references.lock)
                if not await sessions.run_async(recheck_placement):
                    choices = await sessions.run_async(target_choices, runtime, context)
                    return tool_failure(
                        "agent_not_allowed",
                        SUBAGENT_TARGET_NOT_ALLOWED_MESSAGE_TEMPLATE.format(
                            target=target_agent_id, choices=choices
                        ),
                    )
            async with coordinator._admission_lock:
                refusal = await coordinator._limit_refusal(
                    caller, settings, can_stop=context.can_call(BACKGROUND_TASKS_TOOL_NAME)
                )
                if refusal is not None:
                    return refusal
                if context.is_cancelled():
                    return tool_failure(
                        "run_cancelled", "Your Run was cancelled before the Sub-Agent started."
                    )
                # Past this check the start completes even when the calling Run is
                # cancelled meanwhile: once the child Run exists, the Parent must
                # receive this result, or it takes the call as unfinished and may
                # start the same work a second time.
                return await finish_despite_cancel(
                    _start_subagent(
                        coordinator,
                        context,
                        cast(str, arguments["content"]),
                        target_agent_id,
                        target_project_id,
                        description=description,
                        overrides=overrides,
                        temporary_parent=temporary_parent,
                        notes=notes,
                        secrets=passed,
                        release_preparation=preparation.release,
                        lifecycle=lifecycle.pop_all(),
                    )
                )


async def _start_subagent(
    coordinator: SubAgentCoordinator,
    context: ToolContext,
    content: str,
    target_agent_id: str,
    target_project_id: str | None,
    *,
    description: str,
    overrides: dict[str, Any],
    temporary_parent: TemporarySessionBinding | None,
    notes: list[str],
    secrets: list[str] | None = None,
    release_preparation: Callable[[], None],
    lifecycle: AsyncExitStack,
) -> JsonObject:
    """Create the Sub-Agent Session, start its Run and return the ``run`` result.

    A Run that cannot start removes the Session again, so no Sub-Agent
    exists without its first Run.
    """
    runtime = coordinator._runtime
    sessions = runtime.chat_sessions
    # Release the transferred placement guard before activity I/O and notices.
    async with lifecycle:
        new_subagent_id = new_id("sub")
        parent = _caller(context)
        parent_generation_id = context.session_generation_id
        if parent_generation_id is None:
            parent_generation_id = (await sessions.get_async(parent)).generation_id
        session = await sessions.run_async(
            _open_subagent_session,
            runtime,
            target_agent_id,
            target_project_id,
            _session_title(description),
            new_subagent_id,
            context,
            overrides,
        )
        address = session.address
        passed_only = context.subagent_session

        async def execute(run: Run) -> Any:
            # The manager invokes the executor only after this exact generation
            # has admitted the Run. Chat commits the grant note with its input.
            note = None
            if secrets:
                note = await _pass_secrets(
                    coordinator, parent, address, secrets, passed_only=passed_only
                )
            executor = runtime.chat_loop.run_executor(
                content,
                parent_agent_input=True,
                temporary_parent_binding=temporary_parent,
                context_note=note,
            )
            return await executor(run)

        try:
            run = await runtime.chat_run_manager.start(
                address,
                execute,
                admission=_admission(
                    runtime,
                    context,
                    new_subagent_id,
                    _child_working_project(context, target_project_id),
                    expected_session_generation_id=session.generation_id,
                ),
            )
            await run.wait_admitted()
        except Exception:
            assert session.generation_id is not None
            release_preparation()
            await _remove_unstarted_session(runtime, address, session.generation_id)
            raise
    activity = await coordinator._activities.ensure(
        address, session.generation_id, parent=parent, parent_generation_id=parent_generation_id
    )
    activity_file = activity.path.as_posix() if activity is not None else None
    _LOGGER.info(
        "Sub-agent started (subagent=%s parent_run=%s parent_session=%s child_session=%s "
        "agent=%s run=%s)",
        new_subagent_id,
        context.run_id,
        context.session_id,
        address.session_id,
        target_agent_id,
        run.id,
    )
    await _emit(
        context,
        SUBAGENT_SESSION_STARTED_EVENT,
        _event_data(
            new_subagent_id,
            address,
            status="running",
            run_id=run.id,
            activity_file=activity_file,
        ),
    )
    result = _public_identity(new_subagent_id, address)
    result["status"] = "running"
    result["note"] = " ".join([*notes, SUBAGENT_STARTED_NOTE])
    if activity is not None and activity_file is not None:
        result["activity_note"] = SUBAGENT_ACTIVITY_NOTE_TEMPLATE.format(path=activity_file)
    return tool_success(result)


async def _pass_secrets(
    coordinator: SubAgentCoordinator,
    parent: SessionAddress,
    child: SessionAddress,
    names: list[str],
    *,
    passed_only: bool,
) -> str:
    """Grant the Sub-Agent's Session the named Secrets and tell it which they are."""
    assert coordinator._secrets is not None
    granted = await settle_before_cancelling(
        coordinator._secrets.pass_to_session_async(
            parent,
            names,
            child,
            passed_only=passed_only,
        )
    )
    lines = "\n".join(secret_line(secret) for secret in granted)
    return SUBAGENT_SECRETS_NOTE_TEMPLATE.format(secrets=lines, use_hint=SECRET_USE_HINT)


def _start_location_refusal(target: str) -> JsonObject:
    return tool_failure(
        "computer_not_allowed",
        f"Nothing was started. This Session cannot use the working directory of Agent {target}. "
        "Tell the user why. If your own Agent can serve the same purpose here, omit agent_id "
        "and identify it as your Sub-Agent; otherwise ask the user.",
        retryable=False,
    )
