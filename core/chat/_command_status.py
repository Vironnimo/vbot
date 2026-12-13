"""Private Built-in Command model and status operations."""

from __future__ import annotations

from datetime import datetime, tzinfo
from functools import partial
from typing import TYPE_CHECKING, Any

from core.chat.commands import (
    _COMMAND_WORKERS,
    _LOGGER,
    CommandExecutionContext,
    CommandFeedback,
    CommandOutcome,
    CommandResourceChange,
    NewSessionCommandContext,
    _command_session_io,
    _has_exception_name,
    _require_dependency,
    _session_change,
)
from core.chat.messages import ChatMessage
from core.chat.status_report import (
    STATUS_PLACEHOLDER,
    ActivityStateLookup,
    ContextWindowResolver,
    ReasoningRenderDescriber,
    StatusActivity,
    StatusSessionFacts,
    WireProfileDescriber,
    build_status_reply,
    resolve_reported_thinking_effort,
    resolve_status_activity,
    resolve_status_context_window,
    resolve_status_model_details,
    resolve_status_project_label,
    resolve_status_sampling,
    resolve_status_wire_profile,
    status_session_facts_from_snapshot,
)
from core.projects import AgentOverrides, format_agent_address
from core.runs import ChatRunManager
from core.sessions import (
    AGENT_DEFAULT_PROJECT,
    SESSION_WORKING_PROJECT_META_KEY,
    SessionAddress,
)
from core.settings.settings import effective_timezone_name
from core.utils.timestamps import named_timezone
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.agents import AgentStore
    from core.automation import AutomationReferences
    from core.models.models import ModelRegistry
    from core.projects import AgentResolver, ProjectStore, RuntimeAgent
    from core.providers.providers import ProviderRegistry
    from core.sessions import ChatSessionManager


_MODEL_ORIGIN_NOT_CONFIGURED = "not configured"

_IDENTITY_MODEL_ORIGINS: dict[str | None, str] = {
    "session": "this session",
    "agent": "agent configuration",
    "global_default": "global default",
}

_PROJECT_MODEL_ORIGINS: dict[str | None, str] = {
    "session": "this session",
    "override": "project agent override",
    "agent": "agent file in repo",
    "project_default": "project default",
    "global_default": "global default",
}

MODEL_RESET_TOKEN = "reset"


async def _execute_model(
    context: CommandExecutionContext | NewSessionCommandContext,
    argument: str | None,
    *,
    agent_resolver: AgentResolver | None,
    agents: AgentStore | None,
    projects: ProjectStore | None,
    sessions: ChatSessionManager | None,
    automation_references: AutomationReferences | None,
) -> CommandOutcome:
    """Read or change the Model, leaving a draft's local overrides with its accessor."""
    if argument is None:
        return await _model_summary_outcome(
            context.agent_id,
            context.project_id,
            agent_resolver=agent_resolver,
            session_id=context.session_id if isinstance(context, CommandExecutionContext) else None,
            new_session_overrides=(
                context.agent_overrides if isinstance(context, NewSessionCommandContext) else None
            ),
        )

    resolver = _require_dependency(agent_resolver, "AgentResolver")
    sessions = _require_dependency(sessions, "ChatSessionManager")
    references = _require_dependency(automation_references, "AutomationReferences")
    is_reset = argument.lower() == MODEL_RESET_TOKEN
    model = "" if is_reset else argument
    agent_id, project_id = context.agent_id, context.project_id

    async def save() -> CommandOutcome:
        selected, changed = await sessions.run_async(
            _apply_model_setting,
            context,
            model,
            resolver=resolver,
            agents=agents,
            projects=projects,
        )
        changes = []
        if isinstance(context, CommandExecutionContext):
            changes.append(_session_change(project_id, agent_id, context.session_id))
        if changed:
            changes.append(CommandResourceChange(kind="projects" if project_id else "agents"))
            _LOGGER.info(
                "Agent model configuration %s (agent=%s field=model)",
                "reset" if is_reset else "updated",
                format_agent_address(agent_id, project_id),
            )
        # Publish inside cancellation settlement. The RPC observer deduplicates
        # the same final facts, and a Channel uses the dispatcher's observer.
        for change in changes:
            context.report_change(change)

        action = "reset" if is_reset else "set"
        target = f" to {selected}" if selected else ""
        scope = "new sessions with this agent"
        if isinstance(context, CommandExecutionContext):
            scope = f"this session and {scope}"
        text = f"Model {action}{target} for {scope}."
        if isinstance(context, CommandExecutionContext) and not selected:
            text += " No default model is configured."
        return CommandOutcome(
            command="model",
            feedback=CommandFeedback(kind="notice", text=text),
            facts={"agent_id": agent_id, "model": model},
            resource_changes=tuple(changes),
        )

    async with references.lock:
        return await settle_before_cancelling(save())


def _apply_model_setting(
    context: CommandExecutionContext | NewSessionCommandContext,
    model: str,
    *,
    resolver: AgentResolver,
    agents: AgentStore | None,
    projects: ProjectStore | None,
) -> tuple[str | None, bool]:
    """Return the selected Model and whether the Agent's own setting changed."""
    agent_id, project_id = context.agent_id, context.project_id
    if project_id is None:
        agents = _require_dependency(agents, "AgentStore")
        previous = agents.get_raw(agent_id).model
    else:
        projects = _require_dependency(projects, "ProjectStore")
        previous = projects.get(project_id).overrides.get(agent_id, {}).get("model") or ""
    if isinstance(context, CommandExecutionContext):
        stored = resolver.remember_session_settings(
            SessionAddress(project_id, agent_id, context.session_id),
            {"model": model} if model else {},
            reset_model=not model,
        )
        return stored.model, previous != model

    if model:
        resolver.require_chat_model_configured(model)
    if previous != model:
        resolver.preserve_agent_sessions(project_id, agent_id)
        if project_id is None:
            assert agents is not None
            agents.update(agent_id, model=model)
        else:
            assert projects is not None
            if model:
                projects.set_override(project_id, agent_id, "model", model)
            else:
                projects.clear_override(project_id, agent_id, "model")
    return model, previous != model


async def _model_summary_outcome(
    agent_id: str,
    project_id: str | None,
    *,
    agent_resolver: AgentResolver | None,
    session_id: str | None = None,
    new_session_overrides: AgentOverrides | None = None,
) -> CommandOutcome:
    return CommandOutcome(
        command="model",
        feedback=CommandFeedback(
            kind="detail",
            text=await _COMMAND_WORKERS.run(
                partial(
                    _build_model_summary,
                    agent_resolver=agent_resolver,
                    new_session_overrides=new_session_overrides,
                ),
                agent_id,
                project_id,
                session_id,
            ),
        ),
    )


async def _execute_status(
    context: CommandExecutionContext,
    argument: str | None,
    *,
    activity_state: ActivityStateLookup | None,
    agent_resolver: AgentResolver | None,
    chat_runs: ChatRunManager,
    context_window_resolver: ContextWindowResolver | None,
    models: ModelRegistry | None,
    projects: ProjectStore | None,
    providers: ProviderRegistry | None,
    reasoning_render_describer: ReasoningRenderDescriber | None,
    sessions: ChatSessionManager | None,
    started_at: datetime | None,
    storage: Any | None,
    wire_profile_describer: WireProfileDescriber | None,
) -> CommandOutcome:
    agent = await _status_agent(
        agent_resolver, context.agent_id, context.project_id, session_id=context.session_id
    )
    status_session: list[ChatMessage] | StatusSessionFacts = []
    # The Project the Session works in; a Project Session works in its own.
    working_project_id = context.project_id
    address = SessionAddress(context.project_id, context.agent_id, context.session_id)
    try:
        if sessions is not None:
            session = await _command_session_io(sessions, "get_async", "get", address)
            snapshot = await _command_session_io(
                session,
                "status_snapshot_async",
                "status_snapshot",
            )
            status_session = await _COMMAND_WORKERS.run(
                status_session_facts_from_snapshot, snapshot
            )
            working_project_id = await _command_session_io(
                sessions,
                "metadata_value_async",
                "metadata_value",
                address,
                SESSION_WORKING_PROJECT_META_KEY,
            )
    except Exception as error:
        log = _LOGGER.warning if _has_exception_name(error, "ChatSessionError") else _LOGGER.error
        log(
            "Failed to load session %r for agent %r while building /status reply",
            context.session_id,
            context.agent_id,
            exc_info=True,
        )
    return await _status_outcome(
        agent,
        status_session,
        resolve_status_activity(chat_runs, address, activity_state),
        working_project_id,
        context_window_resolver=context_window_resolver,
        models=models,
        projects=projects,
        providers=providers,
        reasoning_render_describer=reasoning_render_describer,
        started_at=started_at,
        storage=storage,
        wire_profile_describer=wire_profile_describer,
    )


async def _execute_status_without_session(
    context: NewSessionCommandContext,
    argument: str | None,
    *,
    agent_resolver: AgentResolver | None,
    context_window_resolver: ContextWindowResolver | None,
    models: ModelRegistry | None,
    projects: ProjectStore | None,
    providers: ProviderRegistry | None,
    reasoning_render_describer: ReasoningRenderDescriber | None,
    started_at: datetime | None,
    storage: Any | None,
    wire_profile_describer: WireProfileDescriber | None,
) -> CommandOutcome:
    """``/status`` for a new Session: the Agent as its first Run would run, no History.

    The Project shown is the one the new Session would work in.
    """
    agent = await _status_agent(
        agent_resolver,
        context.agent_id,
        context.project_id,
        new_session_overrides=context.agent_overrides,
    )
    working_project_id: str | None
    if context.project_id is not None:
        working_project_id = context.project_id
    elif context.working_project_id is AGENT_DEFAULT_PROJECT:
        working_project_id = getattr(agent, "root_project_id", None)
    else:
        working_project_id = context.working_project_id
    return await _status_outcome(
        agent,
        [],
        StatusActivity(activity="idle", run_id=None, created_at=None, updated_at=None),
        working_project_id,
        context_window_resolver=context_window_resolver,
        models=models,
        projects=projects,
        providers=providers,
        reasoning_render_describer=reasoning_render_describer,
        started_at=started_at,
        storage=storage,
        wire_profile_describer=wire_profile_describer,
    )


async def _status_agent(
    agent_resolver: AgentResolver | None,
    agent_id: str,
    project_id: str | None,
    *,
    session_id: str | None = None,
    new_session_overrides: AgentOverrides | None = None,
) -> RuntimeAgent | None:
    """Resolve the Agent a ``/status`` reply describes; a failure degrades to ``None``."""
    if agent_resolver is None:
        return None
    try:
        if session_id is not None:
            return await agent_resolver.resolve_agent_async(
                project_id, agent_id, session_id=session_id
            )
        return await agent_resolver.resolve_agent_async(
            project_id, agent_id, new_session_overrides=new_session_overrides
        )
    except Exception as error:
        log = (
            _LOGGER.warning if _has_exception_name(error, "AgentResolutionError") else _LOGGER.error
        )
        log(
            "Failed to resolve agent %r while building /status reply",
            agent_id,
            exc_info=True,
        )
        return None


async def _status_outcome(
    agent: RuntimeAgent | None,
    status_session: list[ChatMessage] | StatusSessionFacts,
    activity: StatusActivity,
    working_project_id: str | None,
    *,
    context_window_resolver: ContextWindowResolver | None,
    models: ModelRegistry | None,
    projects: ProjectStore | None,
    providers: ProviderRegistry | None,
    reasoning_render_describer: ReasoningRenderDescriber | None,
    started_at: datetime | None,
    storage: Any | None,
    wire_profile_describer: WireProfileDescriber | None,
) -> CommandOutcome:
    model_details = await _COMMAND_WORKERS.run(
        resolve_status_model_details, agent, models, providers
    )
    context_window = await resolve_status_context_window(agent, context_window_resolver)
    # Resolving the Connection reads credential state, so it runs off the loop.
    wire_profile = await _COMMAND_WORKERS.run(
        resolve_status_wire_profile, agent, wire_profile_describer
    )
    actual_thinking_effort = await _COMMAND_WORKERS.run(
        resolve_reported_thinking_effort,
        agent=agent,
        models=models,
        model_details=model_details,
        describe_render=reasoning_render_describer,
    )
    text = build_status_reply(
        agent,
        status_session,
        context_window,
        started_at,
        model_details.display_name,
        activity,
        actual_thinking_effort=actual_thinking_effort,
        project_label=resolve_status_project_label(projects, working_project_id),
        sampling_status=resolve_status_sampling(agent, model_details),
        timezone=_status_timezone(storage=storage),
        wire_profile=wire_profile,
    )
    return CommandOutcome(
        command="status",
        feedback=CommandFeedback(kind="detail", text=text),
    )


def _build_model_summary(
    agent_id: str,
    project_id: str | None,
    session_id: str | None,
    *,
    agent_resolver: AgentResolver | None,
    new_session_overrides: AgentOverrides | None = None,
) -> str:
    """Describe the session's current model and where it resolves from.

    Reads the resolver's provenance seam once (``effective_config``): the model
    value is what the next run would use (already post-override), and its source names
    the winning tier. Without ``session_id`` it describes a new Session, whose
    ``new_session_overrides`` Model counts as its own. None-guarded like
    ``/status`` so a minimally constructed dispatcher degrades to a placeholder
    instead of crashing; a resolver error is logged and degrades to placeholder +
    "not configured".
    """
    model = STATUS_PLACEHOLDER
    source: str | None = None
    if agent_resolver is not None:
        try:
            effective = agent_resolver.effective_config(project_id, agent_id, session_id=session_id)
            if new_session_overrides is not None and new_session_overrides.model is not None:
                effective["model"] = {"value": new_session_overrides.model, "source": "session"}
            model_field = effective.get("model", {})
            value = model_field.get("value")
            model = (value or "").strip() or STATUS_PLACEHOLDER
            source = model_field.get("source")
        except Exception as error:
            log = (
                _LOGGER.warning
                if _has_exception_name(error, "AgentResolutionError")
                else _LOGGER.error
            )
            log(
                "Failed to resolve agent %r while building /model reply",
                agent_id,
                exc_info=True,
            )
    return f"Current model: {model}\nSource: {_model_origin(project_id, source)}"


def _model_origin(project_id: str | None, source: str | None) -> str:
    """Return where the session's current model comes from, in plain English.

    Maps the provenance ``source`` tier (from ``effective_config``) onto the
    wire wording, keyed by session kind so identity and project sessions read
    differently. A ``None`` source (chain fully fell through) reports "not
    configured".
    """
    if project_id is None:
        return _IDENTITY_MODEL_ORIGINS.get(source, _MODEL_ORIGIN_NOT_CONFIGURED)
    return _PROJECT_MODEL_ORIGINS.get(source, _MODEL_ORIGIN_NOT_CONFIGURED)


def _status_timezone(*, storage: Any | None) -> tzinfo | None:
    if storage is None:
        return None
    try:
        return named_timezone(effective_timezone_name(storage.load_settings()))
    except AttributeError, OSError, ValueError:
        _LOGGER.warning("Failed to load application timezone", exc_info=True)
        return None
