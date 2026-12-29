"""Sub-Agent target admission, Session setup and operation projections."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, cast

from core.agents import is_builtin_agent
from core.computers import normalize_execution
from core.projects import (
    AgentOverrides,
    AgentResolutionError,
    ModelConfigurationError,
    ResolutionAgentNotFoundError,
    ResolutionProjectNotFoundError,
    format_agent_address,
    parse_agent_address,
)
from core.runs import (
    Run,
    RunAdmission,
    RunKind,
    RunNotFoundError,
)
from core.sessions import (
    AGENT_DEFAULT_PROJECT,
    SESSION_AUTO_TITLE_INITIALIZED_KEY,
    SESSION_AUTO_TITLE_KEY,
    SESSION_EPHEMERAL_META_KEY,
    SessionAddress,
    TemporarySessionBinding,
)
from core.settings import validate_thinking_effort
from core.subagents._constants import (
    DEFAULT_MAX_ACTIVE_SUBAGENTS,
    DEFAULT_MAX_ACTIVE_SUBAGENTS_TOTAL,
    DEFAULT_MAX_SUBAGENT_DEPTH,
    SUBAGENT_MODEL_LOOKUP_HINT,
    SUBAGENT_SESSION_MODEL_UNUSABLE_MESSAGE_TEMPLATE,
    SUBAGENT_SESSION_SETTINGS_UNREADABLE_MESSAGE_TEMPLATE,
    SUBAGENT_SESSION_TITLE_MAX_CHARACTERS,
    SUBAGENT_TARGET_UNAVAILABLE_MESSAGE_TEMPLATE,
)
from core.subagents._interpretation import (
    optional_text,
)
from core.subagents.links import (
    SubAgentLink,
    _link_metadata,
    depth_limit_reached,
)
from core.tools.availability import subagent_allowed_agents
from core.tools.tools import (
    JsonObject,
    ToolContext,
    tool_failure,
)
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.agents._types import RuntimeDelegationBinding
    from core.computers.ssh import SshDirectory
    from core.runtime.interfaces import RuntimeServices
    from core.sessions.session import ChatSession
    from core.subagents.subagents import SubAgentCoordinator


_LOGGER = get_logger("subagents")


def _caller(context: ToolContext) -> SessionAddress:
    return SessionAddress(
        project_id=context.project_id, agent_id=context.agent_id, session_id=context.session_id
    )


def _admission(
    runtime: RuntimeServices,
    context: ToolContext,
    subagent_id: str,
    working_project_id: str | None,
    *,
    expected_session_generation_id: str | None = None,
) -> RunAdmission:
    try:
        parent_source = runtime.chat_run_manager.get(context.run_id).capture_continuation_source()
    except RunNotFoundError:
        parent_source = None
    return RunAdmission(
        working_project_id=working_project_id,
        run_kind=RunKind.SUBAGENT,
        work_id=subagent_id,
        owner=context.execution_owner,
        parent_source=parent_source,
        contributes_to_agent_activity=context.execution_owner is None,
        expected_session_generation_id=expected_session_generation_id,
    )


def _public_identity(subagent_id: str, address: SessionAddress) -> JsonObject:
    """Identify a Sub-Agent for the calling Agent; ``agent_id`` is what the Tool accepts."""
    data: JsonObject = {
        "id": subagent_id,
        "agent_id": format_agent_address(address.agent_id, address.project_id),
        "session_id": address.session_id,
    }
    if address.project_id is not None:
        data["project_id"] = address.project_id
    return data


def _event_data(
    subagent_id: str,
    address: SessionAddress,
    *,
    status: str,
    run_id: str | None = None,
    activity_file: str | None = None,
) -> JsonObject:
    """Describe a Sub-Agent for WebUI events, with bare ids."""
    data: JsonObject = {
        "id": subagent_id,
        "agent_id": address.agent_id,
        "session_id": address.session_id,
        "status": status,
        "delivery": "automatic",
        "activity_file": activity_file,
    }
    if address.project_id is not None:
        data["project_id"] = address.project_id
    if run_id is not None:
        data["run_id"] = run_id
    return data


async def _emit(context: ToolContext, event: str, data: JsonObject) -> None:
    await context.emit(
        event,
        {
            "tool_call": {
                "id": context.tool_call_id,
                "index": context.tool_call_index,
                "name": context.tool_name,
            },
            "data": data,
        },
    )


async def _run_end(run: Run) -> None:
    try:
        await run.wait()
    except Exception:
        return


def _latest_tool_name(run: Run) -> str | None:
    for event in reversed(run.events):
        if event.type != "tool_call_started":
            continue
        tool_call = event.payload.get("tool_call")
        if isinstance(tool_call, dict):
            name = tool_call.get("name")
            if isinstance(name, str) and name:
                return name
    return None


def _session_title(description: str) -> str:
    return " ".join(description.split())[:SUBAGENT_SESSION_TITLE_MAX_CHARACTERS]


def _open_subagent_session(
    runtime: RuntimeServices,
    agent_id: str,
    project_id: str | None,
    title: str,
    subagent_id: str,
    context: ToolContext,
    overrides: dict[str, Any],
) -> ChatSession:
    """Create the Sub-Agent Session, title it, link it to its Parent and store *overrides*.

    Blocking. One creation transaction keeps title, Parent link and settings
    together even when storage fails. The Session works in
    :func:`_child_working_project`. A restricted Parent's Permission Boundary is
    stored with the overrides as the Session's ceiling: no Run of the Sub-Agent,
    also after a later ``send``, gets more access than the Parent had. Each
    ``send`` joins the Parent's boundary at that time into it. A Sub-Agent of
    an Ephemeral Session is ephemeral too.
    """
    sessions = runtime.chat_sessions
    stored = dict(overrides)
    ceiling = context.permissions.to_ceiling_dict(source="parent")
    if ceiling is not None:
        stored["permission_ceiling"] = ceiling
    metadata = AgentOverrides.from_stored(stored).session_metadata()
    metadata.update(
        _link_metadata(
            subagent_id=subagent_id,
            parent=_caller(context),
            run_id=context.run_id,
            tool_call_id=context.tool_call_id,
            tool_call_index=context.tool_call_index,
        )
    )
    metadata[SESSION_AUTO_TITLE_KEY] = title
    metadata[SESSION_AUTO_TITLE_INITIALIZED_KEY] = True
    metadata["execution"] = normalize_execution(context.execution)
    if context.ssh_directory is not None:
        metadata["execution"]["ssh_directory"] = context.ssh_directory.to_dict()
    # Delegated work of an Ephemeral Session expires with it.
    if sessions.metadata_value(_caller(context), SESSION_EPHEMERAL_META_KEY) is True:
        metadata[SESSION_EPHEMERAL_META_KEY] = True
    return sessions.create(
        agent_id,
        project_id=project_id,
        metadata=metadata,
        ssh_directory=(
            context.ssh_directory
            if project_id is None and context.working_project_id is None
            else None
        ),
        working_project_id=(
            AGENT_DEFAULT_PROJECT
            if project_id is not None
            else _child_working_project(context, project_id)
        ),
    )


def _narrow_session_execution(
    runtime: RuntimeServices, address: SessionAddress, execution: JsonObject
) -> None:
    """Pass a Parent's current computer ceiling without changing the child's target."""
    permitted = set(normalize_execution(execution)["allowed_computer_ids"])

    def narrow(metadata: JsonObject) -> None:
        stored = metadata.get("execution")
        current = normalize_execution(stored)
        current["allowed_computer_ids"] = [
            computer_id
            for computer_id in current["allowed_computer_ids"]
            if computer_id in permitted
        ]
        metadata["execution"] = {**(stored if isinstance(stored, dict) else {}), **current}

    runtime.chat_sessions.mutate_metadata(address, narrow)


async def _remove_unstarted_session(
    runtime: RuntimeServices, address: SessionAddress, generation_id: str
) -> None:
    """Discard only the unused generation whose first Run could not start."""
    sessions = runtime.chat_sessions
    try:
        async with runtime.chat_run_manager.session_admission_guard(address, created_session=True):
            await sessions.run_async(sessions.discard_unused, address, generation_id)
    except Exception:
        _LOGGER.warning(
            "Could not remove a Sub-Agent Session whose Run did not start (session=%s)",
            address.session_id,
            exc_info=True,
        )


def _child_working_project(context: ToolContext, target_project_id: str | None) -> str | None:
    """Return the Project a new Sub-Agent Session works in.

    A Team target works in its Team's Project. An Identity target, including a
    copy of the Parent itself, works where the Parent's Run works, so delegated
    work stays in the Parent's working Project (or its Workspace).
    """
    return target_project_id if target_project_id is not None else context.working_project_id


def _load_subagent_settings(runtime: RuntimeServices) -> dict[str, int]:
    settings = runtime.storage.load_subagent_settings()
    return {
        "max_subagent_depth": _positive_int(
            settings.get("max_subagent_depth"), DEFAULT_MAX_SUBAGENT_DEPTH
        ),
        "max_active_subagents": _positive_int(
            settings.get("max_active_subagents"), DEFAULT_MAX_ACTIVE_SUBAGENTS
        ),
        "max_active_subagents_total": _positive_int(
            settings.get("max_active_subagents_total"), DEFAULT_MAX_ACTIVE_SUBAGENTS_TOTAL
        ),
    }


def _nesting_limit_reached(runtime: RuntimeServices, address: SessionAddress) -> int | None:
    """Return the nesting limit when the Session at *address* has reached it, else ``None``.

    Blocking. A Session at the limit already has that many Parents, so it cannot
    start a Sub-Agent; its depth is fixed when it is created.
    """
    limit = _load_subagent_settings(runtime)["max_subagent_depth"]
    return limit if depth_limit_reached(runtime.chat_sessions, address, limit) else None


def _positive_int(value: Any, default: int) -> int:
    if isinstance(value, int) and value > 0:
        return value
    return default


def _parse_session_overrides(arguments: JsonObject) -> dict[str, Any]:
    """Parse the Sub-Agent Session's Agent overrides the call sets.

    An omitted field keeps the Session's current value: the Agent's own for a
    new Sub-Agent, the stored override for an existing one. An empty
    ``thinking_effort`` string counts as omitted.
    """
    model = optional_text(arguments, "model")
    thinking_effort: str | None = None
    raw = arguments.get("thinking_effort")
    if isinstance(raw, str) and raw:
        thinking_effort = cast(
            str, validate_thinking_effort(raw, label="thinking_effort", allow_none=False)
        )
    overrides: dict[str, Any] = {}
    if model is not None:
        overrides["model"] = model
    if thinking_effort is not None:
        overrides["thinking_effort"] = thinking_effort
    return overrides


async def _model_refusal(
    coordinator: SubAgentCoordinator,
    caller: ToolContext,
    model: str | None,
    error: ModelConfigurationError,
) -> JsonObject:
    """Offer discovery only for the caller's own explicitly rejected Model."""
    message = str(error)
    check = coordinator._can_suggest_cli
    if model and model == error.unusable_model and check is not None:
        from core.chat import parse_bare_model

        # A CLI example is executable. Never interpolate a pin, option or shell syntax.
        term = parse_bare_model(model).rsplit("/", 1)[-1]
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", term):
            command = f"vbot model list --task chat --query {term}"
            try:
                if await check(caller, command):
                    message += SUBAGENT_MODEL_LOOKUP_HINT.format(command=command)
            except Exception:
                # A failed availability check must not replace the original refusal.
                _LOGGER.warning("Could not check CLI access for a Sub-Agent Model lookup")
    return tool_failure("invalid_arguments", message)


async def _validate_target_agent(
    coordinator: SubAgentCoordinator,
    target_agent_id: str,
    project_id: str | None,
    *,
    model: str | None = None,
    temporary_parent_binding: TemporarySessionBinding | None = None,
    caller: ToolContext,
    overrides: dict[str, Any],
) -> JsonObject | None:
    """Validate that the target resolves under its addressed Project and can run.

    Only a missing Agent (unknown, off-Team or the built-in Librarian) or
    Project reports ``agent_not_found`` / ``project_not_found``; a target that
    cannot run reports ``agent_unavailable`` with the resolver's reason, and a
    requested *model* that cannot run reports ``invalid_arguments``.
    """
    runtime = coordinator._runtime
    allow_ssh = (caller.ssh_directory or False) if not caller.permissions.restricted else False
    try:
        own_agent = caller.agent_id == target_agent_id and caller.project_id == project_id
        if own_agent and caller.agent_model:
            overrides.setdefault("model", caller.agent_model)
            if "thinking_effort" not in overrides and caller.agent_thinking_effort:
                overrides["thinking_effort"] = caller.agent_thinking_effort
        if temporary_parent_binding is not None:
            target = await runtime.agent_resolver.resolve_temporary_agent_async(
                temporary_parent_binding.address,
                generation_id=temporary_parent_binding.generation_id,
                session=temporary_parent_binding.address,
            )
        elif own_agent:
            parent_settings = await runtime.agent_resolver.session_overrides_async(_caller(caller))
            # Only the access choice travels. Grants belong to the Session that received them.
            if parent_settings.permission_profile is not None:
                overrides["permission_profile"] = parent_settings.permission_profile
            elif parent_settings.permission_rules is not None:
                overrides["permission_rules"] = dict(parent_settings.permission_rules)
            fallback = {} if caller.agent_model else parent_settings.as_dict()
            target = await runtime.agent_resolver.resolve_agent_async(
                project_id,
                target_agent_id,
                new_session_overrides=AgentOverrides.from_stored(fallback | overrides),
                allow_ssh=allow_ssh,
            )
        else:
            if model is None and project_id is not None:
                caller_model = caller.agent_model
                if not caller_model:
                    parent_address = _caller(caller)
                    binding = await runtime.chat_sessions.run_async(
                        runtime.chat_sessions.temporary_binding, parent_address
                    )
                    if binding is not None:
                        parent = await runtime.agent_resolver.resolve_temporary_agent_async(
                            parent_address,
                            generation_id=binding.generation_id,
                            session=parent_address,
                        )
                    else:
                        parent = await runtime.agent_resolver.resolve_agent_async(
                            caller.project_id,
                            caller.agent_id,
                            session_id=caller.session_id,
                            allow_ssh=allow_ssh,
                        )
                    caller_model = parent.model
                target = await runtime.agent_resolver.resolve_delegated_agent_async(
                    project_id, target_agent_id, caller_model=caller_model, allow_ssh=allow_ssh
                )
                if getattr(target, "model_inherit", False):
                    overrides["model"] = caller_model
            else:
                target = await runtime.agent_resolver.resolve_agent_async(
                    project_id,
                    target_agent_id,
                    new_session_overrides=AgentOverrides.from_stored(overrides),
                    allow_ssh=allow_ssh,
                )
        if is_builtin_agent(target):
            raise ResolutionAgentNotFoundError(f"Agent not found: {target_agent_id}")
        if caller.ssh_directory is not None:
            from core.chat._run_permissions import require_ssh_prompt_access
            from core.chat.errors import ChatError

            try:
                require_ssh_prompt_access(target, None)
            except ChatError as error:
                return tool_failure(
                    "agent_unavailable",
                    SUBAGENT_TARGET_UNAVAILABLE_MESSAGE_TEMPLATE.format(
                        target=format_agent_address(target_agent_id, project_id), reason=error
                    ),
                    retryable=False,
                )
        if model is not None:
            await runtime.agent_resolver.require_model_configured_async(model)
        captured = AgentOverrides.from_stored(overrides).capture(target).capture_access(target)
        overrides.update(captured.session_metadata().get("agent_overrides", {}))
    except ResolutionProjectNotFoundError as error:
        return tool_failure("project_not_found", str(error))
    except ResolutionAgentNotFoundError as error:
        return tool_failure("agent_not_found", str(error))
    except AgentResolutionError as error:
        return tool_failure(
            "agent_unavailable",
            SUBAGENT_TARGET_UNAVAILABLE_MESSAGE_TEMPLATE.format(
                target=format_agent_address(target_agent_id, project_id), reason=error
            ),
            retryable=False,
        )
    except ModelConfigurationError as error:
        return await _model_refusal(coordinator, caller, model, error)
    return None


async def _validate_continued_session(
    coordinator: SubAgentCoordinator,
    caller: ToolContext,
    link: SubAgentLink,
    *,
    model: str | None,
    allow_ssh: bool | SshDirectory,
) -> JsonObject | None:
    """Refuse a message to a Sub-Agent whose stored Agent settings stop its next Run."""
    resolver = coordinator._runtime.agent_resolver
    try:
        if model is not None:
            await resolver.require_model_configured_async(model)
        stored = await resolver.session_overrides_async(link.session)
    except ModelConfigurationError as error:
        return await _model_refusal(coordinator, caller, model, error)
    except ValueError as error:
        return tool_failure(
            "invalid_arguments",
            SUBAGENT_SESSION_SETTINGS_UNREADABLE_MESSAGE_TEMPLATE.format(id=link.id, reason=error),
        )
    if model is not None or stored.model is None:
        return None
    try:
        await resolver.require_model_configured_async(stored.model)
    except ModelConfigurationError as error:
        # The saved primary can have lost workspace access. Resolve its Session
        # with the same fallback policy as the next Run before rejecting the send.
        try:
            target = await resolver.resolve_agent_async(
                link.session.project_id,
                link.session.agent_id,
                session_id=link.session.session_id,
                session_overrides=stored,
                include_temporary=True,
                allow_ssh=allow_ssh,
            )
        except AgentResolutionError, ModelConfigurationError:
            pass
        else:
            for binding in target.fallback_models:
                try:
                    await resolver.require_model_configured_async(binding)
                except ModelConfigurationError:
                    continue
                return None
        return tool_failure(
            "invalid_arguments",
            SUBAGENT_SESSION_MODEL_UNUSABLE_MESSAGE_TEMPLATE.format(id=link.id, reason=error),
        )
    return None


def _resolve_target_address(address: str, caller_project_id: str | None) -> tuple[str, str | None]:
    """Resolve the Tool's address; a bare address inherits the caller's Project scope."""
    agent_id, addressed_project_id = parse_agent_address(address)
    return agent_id, addressed_project_id or caller_project_id


def _target_binding(
    runtime: RuntimeServices,
    context: ToolContext,
    target_agent_id: str,
    target_project_id: str | None,
) -> RuntimeDelegationBinding | None:
    """Return an explicit Identity grant's captured incarnation, if it has one."""
    if (
        context.project_id is not None
        or target_project_id is not None
        or target_agent_id == context.agent_id
    ):
        return None
    target = runtime.agents.find(target_agent_id)
    if target is not None:
        placement = runtime.agents.resolved_placement(target)
        if placement["kind"] == "private" and not placement["orphaned"]:
            return None
        if placement["kind"] == "chat" and "*" in subagent_allowed_agents(context.tool_settings):
            return None
    elif "*" in subagent_allowed_agents(context.tool_settings):
        return None
    return context.effective_delegation_bindings.get(target_agent_id)


def _target_is_allowed(
    runtime: RuntimeServices,
    context: ToolContext,
    target_agent_id: str,
    target_project_id: str | None,
) -> bool:
    """Check the caller's Tool settings and enforce the Project boundary independently."""
    if context.project_id is not None and target_project_id != context.project_id:
        return False
    if target_agent_id == context.agent_id and target_project_id == context.project_id:
        return True
    allowed = subagent_allowed_agents(context.tool_settings)
    if context.project_id is None and target_project_id is None:
        return runtime.agents.placement_target_allowed(
            context.agent_id,
            target_agent_id,
            listed=target_agent_id in allowed,
            wildcard="*" in allowed,
        )
    if "*" in allowed:
        return True
    address = (
        target_agent_id
        if context.project_id is not None
        else format_agent_address(target_agent_id, target_project_id)
    )
    return address in allowed
