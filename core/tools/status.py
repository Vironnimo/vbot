"""Built-in status tool that reports current or targeted agent/session/runtime status."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import Any
from zoneinfo import ZoneInfoNotFoundError

from core.chat.status_report import (
    ActivityStateLookup,
    ContextWindowResolver,
    ReasoningRenderDescriber,
    StatusActivity,
    build_status_reply,
    resolve_reported_thinking_effort,
    resolve_status_activity,
    resolve_status_context_window,
    resolve_status_model_details,
    resolve_status_project_label,
    resolve_status_sampling,
    status_session_facts_from_snapshot,
)
from core.models.models import ModelRegistry
from core.projects import (
    AgentResolutionError,
    AgentResolver,
    InvalidAgentAddressError,
    ModelConfigurationError,
    ProjectStore,
    ResolutionAgentNotFoundError,
    ResolutionProjectNotFoundError,
    RuntimeAgent,
    format_agent_address,
    parse_agent_address,
)
from core.providers.providers import ProviderRegistry
from core.runs import ChatRunManager
from core.sessions import (
    SESSION_ID_PATTERN,
    SESSION_WORKING_PROJECT_META_KEY,
    ChatSessionManager,
    SessionAddress,
    SessionNotFoundError,
    SessionStatusSnapshot,
)
from core.settings import is_valid_agent_id
from core.tools._background_tasks_arguments import (
    BACKGROUND_TASKS_TOOL_NAME,
    COMMAND_ID_PREFIX,
    SUBAGENT_ID_PREFIX,
)
from core.tools.arguments import optional_string
from core.tools.call_syntax import (
    PLACEHOLDER_WORDS,
    SpellingAliases,
    is_placeholder,
    normalize_call_arguments,
    spelling,
)
from core.tools.contracts import ToolContractError, compile_tool_contract
from core.tools.tools import (
    JsonObject,
    ToolContext,
    ToolDisplay,
    ToolRegistry,
    run_tool_worker,
    tool_failure,
    tool_success,
)
from core.utils.logging import get_logger
from core.utils.timestamps import named_timezone

_LOGGER = get_logger("tools.status")

STATUS_TOOL_NAME = "status"
STATUS_TOOL_DESCRIPTION = (
    "Report a chat Session's activity, active Run, Agent, model, "
    "context and cache usage, and runtime."
)
_STATUS_SESSION_ID_PARAMETER: JsonObject = {
    "type": "string",
    "description": "Session to inspect. Omit for your current Session.",
}
_STATUS_AGENT_ID_PARAMETER: JsonObject = {
    "type": "string",
    "description": "Owner of session_id. Omit for your own Sessions.",
}

STATUS_TOOL_PARAMETERS: JsonObject = {
    "type": "object",
    "properties": {
        "session_id": _STATUS_SESSION_ID_PARAMETER,
        "agent_id": _STATUS_AGENT_ID_PARAMETER,
    },
    "required": [],
}

# ``target`` is ``agent`` or ``agent@project``; ``reason`` is the resolver's explanation.
_AGENT_UNAVAILABLE_MESSAGE_TEMPLATE = (
    "Agent {target} cannot run, so its status cannot be reported: {reason}. Repeating "
    "this call fails the same way until that is fixed. Tell the user that {target} "
    "cannot run and why."
)
_PROJECT_NOT_FOUND_MESSAGE_TEMPLATE = (
    "project does not exist: {project_id}. Status reports only on Sessions of the "
    "current Project, so tell the user that this Project is missing."
)
_AGENT_WITHOUT_SESSION_MESSAGE_TEMPLATE = (
    "To inspect Agent {agent_id}, pass the session_id of the Session you want along with agent_id."
)
_SESSION_NOT_FOUND_MESSAGE_TEMPLATE = "No Session {session_id} exists for Agent {agent_id}."
_SESSION_OWNER_HINT = " If another Agent owns the Session, also pass its agent_id."
# Sub-Agent and background command ids come from ``subagent`` and shell results;
# this Tool reports Sessions. The sentence naming ``background_tasks`` is left out
# when the Agent cannot call it.
_TASK_ID_MESSAGE_TEMPLATE = (
    "status was not run: {task_id} is a {kind} id.{see_task} status reports a chat "
    "Session and takes session_id, with agent_id for another Agent's Session."
)
_SEE_TASK_TEMPLATE = (
    ' To see that {noun}, call background_tasks {{"action": "status", "id": "{task_id}"}}.'
)
_ID_MESSAGE_TEMPLATE = (
    'status was not run: it has no "id" parameter, so {value} is ambiguous. Pass a Session '
    'as "session_id", with "agent_id" for another Agent\'s Session, or omit both to check '
    "your current Session."
)
_FIELD_ALIASES = SpellingAliases(
    {"session_id": ("session", "session_key"), "agent_id": ("agent", "agent_name")}
)
# Words that mean "my current Session"; generated Session ids never take these forms.
_CURRENT_SESSION_WORDS = PLACEHOLDER_WORDS | {"current", "this", "active", "mine"}
_CURRENT_AGENT_WORDS = PLACEHOLDER_WORDS | {"current"}
_ID_KEYS = frozenset({"id", "workid", "subagentid"})
_SESSION_ID_PREFIX = "ses_"
# Set by the normalizer only: a Sub-Agent or background command id the call sent,
# which the handler refuses, naming ``background_tasks`` only when the Agent can
# call it.
_TASK_ID_SENT = "task_id_sent"
# A task id in agent_id, which otherwise names an Agent: only the generated form,
# so that an Agent named such as sub_reviewer stays an Agent.
_GENERATED_TASK_ID = re.compile(r"(?:sub|cmd)_[0-9a-z]{12,16}")


_STATUS_RUNTIME_CONTRACT = compile_tool_contract(
    name=STATUS_TOOL_NAME,
    input_schema={
        **STATUS_TOOL_PARAMETERS,
        "properties": {**STATUS_TOOL_PARAMETERS["properties"], "action": {"enum": ["current"]}},
    },
    require_closed_input=False,
)


def _normalize_status_arguments(arguments: Any) -> Any:
    repaired = normalize_call_arguments(
        _STATUS_RUNTIME_CONTRACT, arguments, enum_fields=("action",), field_aliases=_FIELD_ALIASES
    )
    if not isinstance(repaired, dict):
        return repaired
    action = repaired.pop("action", "current")
    if action != "current":
        raise ValueError(
            f"Unknown status action {json.dumps(action)}. Omit action to read a Session."
        )
    # A legal id can also spell a placeholder or look like a task id. Only its
    # owner can say whether that literal target exists.
    session_id = repaired.get("session_id")
    if is_placeholder(session_id, _CURRENT_SESSION_WORDS) and not (
        isinstance(session_id, str) and SESSION_ID_PATTERN.fullmatch(session_id.strip())
    ):
        repaired.pop("session_id", None)
    agent_id = repaired.get("agent_id")
    if is_placeholder(agent_id, _CURRENT_AGENT_WORDS) and not (
        isinstance(agent_id, str) and is_valid_agent_id(agent_id.strip())
    ):
        repaired.pop("agent_id", None)
    _read_id_field(repaired)
    return repaired


def _read_id_field(arguments: dict[str, Any]) -> None:
    """Read an ``id`` field by what its value is: a Session, a background task, or unknown."""
    given = {key: arguments.pop(key) for key in list(arguments) if spelling(key) in _ID_KEYS}
    for key, value in given.items():
        if is_placeholder(value):
            continue
        text = value.strip() if isinstance(value, str) else value
        if _is_task_id(text):
            arguments[_TASK_ID_SENT] = text
            return
        if spelling(key) == "id" and isinstance(text, str) and text.startswith(_SESSION_ID_PREFIX):
            previous = arguments.get("id")
            if previous is not None and previous != text:
                raise ToolContractError.conflicting_values(
                    "session_id",
                    ("id", previous),
                    (key, value),
                    tool_name=STATUS_TOOL_NAME,
                )
            # Resolve alongside session_id once the owner of a possible literal
            # placeholder is known. Never overwrite either selector here.
            arguments["id"] = text
            continue
        raise ToolContractError(_ID_MESSAGE_TEMPLATE.format(value=json.dumps(value)))


def _is_task_id(value: Any) -> bool:
    """Whether *value* is the id of a Sub-Agent or a background command."""
    return isinstance(value, str) and value.strip().startswith(
        (SUBAGENT_ID_PREFIX, COMMAND_ID_PREFIX)
    )


def _task_id_message(context: ToolContext, task_id: str) -> str:
    if task_id.startswith(SUBAGENT_ID_PREFIX):
        kind = noun = "Sub-Agent"
    else:
        kind, noun = "background command", "command"
    see_task = (
        _SEE_TASK_TEMPLATE.format(noun=noun, task_id=task_id)
        if context.can_call(BACKGROUND_TASKS_TOOL_NAME)
        else ""
    )
    return _TASK_ID_MESSAGE_TEMPLATE.format(task_id=task_id, kind=kind, see_task=see_task)


def _agent_is_missing(resolver: AgentResolver, project_id: str | None, agent_id: str) -> bool:
    try:
        resolver.resolve_agent(project_id, agent_id, require_model=False)
    except ResolutionAgentNotFoundError:
        return True
    except AgentResolutionError, ModelConfigurationError:
        # Preserve an unavailable explicit owner. Resolution of its requested
        # Session reports the failure with any Session Model override applied.
        return False
    return False


def _configured_zone(timezone_name_loader: Callable[[], str] | None) -> tzinfo | None:
    """The configured time zone for the reply's times; UTC when it cannot be loaded.

    The reply names the zone of every time it shows, so the fallback stays visible.
    """
    if timezone_name_loader is None:
        return None
    try:
        return named_timezone(timezone_name_loader())
    except ZoneInfoNotFoundError, ValueError, OSError:
        _LOGGER.warning("status could not load the configured timezone; using UTC", exc_info=True)
        return UTC


@dataclass(frozen=True)
class _StatusTarget:
    """The Session a status call reports on, with the facts read for it."""

    agent: RuntimeAgent
    agent_id: str
    session_id: str
    snapshot: SessionStatusSnapshot
    working_project_id: str | None
    activity: StatusActivity


def make_status_handler(
    agent_resolver: AgentResolver,
    sessions: ChatSessionManager,
    models: ModelRegistry,
    chat_runs: ChatRunManager,
    started_at: datetime | None,
    providers: ProviderRegistry | None = None,
    projects: ProjectStore | None = None,
    context_window_resolver: ContextWindowResolver | None = None,
    reasoning_render_describer: ReasoningRenderDescriber | None = None,
    timezone_name_loader: Callable[[], str] | None = None,
    activity_state: ActivityStateLookup | None = None,
):
    """Create a status tool handler bound to runtime services.

    The blocking lookups and the report run on the Tool workers; the Context
    window is resolved between them, because the Context capacity of the
    route the Agent's Model resolves to is resolved asynchronously.
    """

    def find_target(context: ToolContext, arguments: JsonObject) -> JsonObject | _StatusTarget:
        task_id = arguments.get(_TASK_ID_SENT)
        if isinstance(task_id, str):
            return tool_failure("invalid_arguments", _task_id_message(context, task_id))
        project_id = None
        try:
            requested_agent_id = optional_string(arguments.get("agent_id"), field_name="agent_id")
            requested_session_id = optional_string(
                arguments.get("session_id"), field_name="session_id"
            )
            if requested_agent_id is not None:
                requested_agent_id, project_id = parse_agent_address(requested_agent_id)
                if project_id is not None and project_id != context.project_id:
                    scope = (
                        f"Sessions of Project {context.project_id}"
                        if context.project_id
                        else "Identity Agent Sessions"
                    )
                    return tool_failure(
                        "invalid_arguments",
                        f"Agent {arguments['agent_id']} belongs to Project {project_id}. "
                        f"From here, status can inspect only {scope}.",
                    )
        except InvalidAgentAddressError:
            return tool_failure(
                "invalid_arguments",
                f"Invalid agent_id {json.dumps(requested_agent_id)}. "
                "Pass the owner's Agent id or agent@project address.",
            )
        except ValueError as error:
            return tool_failure("invalid_arguments", str(error))
        other_id = arguments.get("id")
        for candidate in (requested_session_id, other_id):
            if candidate is not None and not SESSION_ID_PATTERN.fullmatch(candidate):
                return tool_failure(
                    "invalid_arguments",
                    f"Invalid session_id {json.dumps(candidate)}. Pass the Session's exact id.",
                )
        if requested_agent_id and requested_agent_id != context.agent_id and project_id is None:
            looks_like_task = _GENERATED_TASK_ID.fullmatch(requested_agent_id)
            if (
                (looks_like_task or is_placeholder(requested_agent_id, _CURRENT_AGENT_WORDS))
                and requested_agent_id not in sessions.list_agent_ids(context.project_id)
                and _agent_is_missing(agent_resolver, context.project_id, requested_agent_id)
            ):
                if looks_like_task:
                    return tool_failure(
                        "invalid_arguments", _task_id_message(context, requested_agent_id)
                    )
                requested_agent_id = None
        agent_id = requested_agent_id or context.agent_id
        if (
            requested_session_id
            and (
                _is_task_id(requested_session_id)
                or is_placeholder(requested_session_id, _CURRENT_SESSION_WORDS)
            )
            and not sessions.exists(
                SessionAddress(context.project_id, agent_id, requested_session_id)
            )
        ):
            if _is_task_id(requested_session_id):
                return tool_failure(
                    "invalid_arguments", _task_id_message(context, requested_session_id)
                )
            requested_session_id = None
        if other_id is not None:
            if requested_session_id is not None and requested_session_id != other_id:
                raise ToolContractError.conflicting_values(
                    "session_id",
                    ("session_id", requested_session_id),
                    ("id", other_id),
                    tool_name=STATUS_TOOL_NAME,
                )
            requested_session_id = other_id
        if requested_agent_id not in (None, context.agent_id) and requested_session_id is None:
            return tool_failure(
                "invalid_arguments",
                _AGENT_WITHOUT_SESSION_MESSAGE_TEMPLATE.format(agent_id=requested_agent_id),
            )

        session_id = requested_session_id or context.session_id

        # Resolve through the one seam so ``/status`` shows the agent profile the
        # run actually uses: a project run (``context.project_id`` set) reports the
        # resolved config-agent profile, an identity run resolves the store agent
        # exactly as before. Only a missing Agent or Project is "not found"; an
        # existing target that cannot run reports why.
        try:
            agent = agent_resolver.resolve_agent(
                context.project_id,
                agent_id,
                session_id=session_id,
                include_temporary=agent_id == context.agent_id and session_id == context.session_id,
            )
        except ResolutionProjectNotFoundError:
            return tool_failure(
                "project_not_found",
                _PROJECT_NOT_FOUND_MESSAGE_TEMPLATE.format(project_id=context.project_id),
                retryable=False,
            )
        except ResolutionAgentNotFoundError:
            hint = (
                " Check the session_id and its owner's agent_id."
                if requested_agent_id is not None
                else " Tell the user this Session's Agent is unavailable."
            )
            return tool_failure(
                "agent_not_found",
                f"Agent not found: {format_agent_address(agent_id, context.project_id)}.{hint}",
            )
        except (AgentResolutionError, ModelConfigurationError) as error:
            return tool_failure(
                "agent_unavailable",
                _AGENT_UNAVAILABLE_MESSAGE_TEMPLATE.format(
                    target=format_agent_address(agent_id, context.project_id), reason=error
                ),
                retryable=False,
            )

        address = SessionAddress(
            project_id=context.project_id, agent_id=agent_id, session_id=session_id
        )
        try:
            snapshot = sessions.get(address).status_snapshot()
            working_project_id = sessions.metadata_value(address, SESSION_WORKING_PROJECT_META_KEY)
        except SessionNotFoundError:
            message = _SESSION_NOT_FOUND_MESSAGE_TEMPLATE.format(
                session_id=session_id, agent_id=agent_id
            )
            if requested_session_id is not None:
                message += " Check the session_id."
                if requested_agent_id is None:
                    message += _SESSION_OWNER_HINT
            return tool_failure("session_not_found", message)

        return _StatusTarget(
            agent=agent,
            agent_id=agent_id,
            session_id=session_id,
            snapshot=snapshot,
            working_project_id=working_project_id,
            activity=resolve_status_activity(chat_runs, address, activity_state),
        )

    def report(target: _StatusTarget, context_window: int | None) -> JsonObject:
        agent = target.agent
        model_details = resolve_status_model_details(agent, models, providers)
        try:
            text = build_status_reply(
                agent,
                status_session_facts_from_snapshot(target.snapshot),
                context_window,
                started_at,
                model_details.display_name,
                target.activity,
                actual_thinking_effort=resolve_reported_thinking_effort(
                    agent=agent,
                    models=models,
                    model_details=model_details,
                    describe_render=reasoning_render_describer,
                ),
                project_label=resolve_status_project_label(projects, target.working_project_id),
                sampling_status=resolve_status_sampling(agent, model_details),
                timezone=_configured_zone(timezone_name_loader),
            )
        except Exception:
            _LOGGER.error("Failed to build status tool reply", exc_info=True)
            raise

        return tool_success(
            {
                "text": text,
                "agent_id": target.agent_id,
                "session_id": target.session_id,
            }
        )

    async def handler(context: ToolContext, arguments: JsonObject) -> JsonObject:
        target = await run_tool_worker(find_target, context, arguments)
        if not isinstance(target, _StatusTarget):
            return target
        context_window = await resolve_status_context_window(target.agent, context_window_resolver)
        return await run_tool_worker(report, target, context_window)

    return handler


def register_status_tool(
    registry: ToolRegistry,
    agent_resolver: AgentResolver,
    sessions: ChatSessionManager,
    models: ModelRegistry,
    chat_runs: ChatRunManager,
    started_at: datetime | None,
    providers: ProviderRegistry | None = None,
    projects: ProjectStore | None = None,
    context_window_resolver: ContextWindowResolver | None = None,
    reasoning_render_describer: ReasoningRenderDescriber | None = None,
    timezone_name_loader: Callable[[], str] | None = None,
    activity_state: ActivityStateLookup | None = None,
) -> None:
    """Register the status tool with a vBot tool registry."""
    registry.register(
        STATUS_TOOL_NAME,
        STATUS_TOOL_DESCRIPTION,
        STATUS_TOOL_PARAMETERS,
        make_status_handler(
            agent_resolver,
            sessions,
            models,
            chat_runs,
            started_at,
            providers,
            projects,
            context_window_resolver,
            reasoning_render_describer,
            timezone_name_loader,
            activity_state,
        ),
        summary="Check a Session's activity, model and usage.",
        open_input_schema=True,
        argument_normalizer=_normalize_status_arguments,
        unadvertised_parameters={_TASK_ID_SENT: {"type": "string"}, "id": {"type": "string"}},
        result_schema={"type": "object", "required": ["text", "agent_id", "session_id"]},
        display=ToolDisplay(),
        parallel_safe=True,
        family="sessions",
    )
