"""Shared `/status` report rendering for the command dispatcher and status tool.

Pure presentation: every resolver here degrades gracefully to placeholders so a
minimally wired caller renders a readable card instead of failing. The command
dispatcher and the ``status`` Tool both call :func:`build_status_reply`; this
module is deliberately its single home (see tests asserting one source of truth).

The dispatcher workflow that gathers inputs lives in
:mod:`core.chat.commands`; this module never touches sessions or queues itself.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from enum import Enum
from typing import TYPE_CHECKING, Any

from core.chat.messages import ChatMessage
from core.chat.usage import aggregate_session_usage, latest_session_context_usage
from core.providers.reasoning import (
    REASONING_INTENT_BUDGET,
    REASONING_INTENT_DEFAULT,
    REASONING_INTENT_OFF,
    REASONING_INTENT_ON,
    ReasoningIntent,
    resolve_reasoning_intent,
)
from core.providers.wire_observations import EXCLUSIVE_GROUP_SEPARATOR, ObservedFacts
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.activity import ActivityName, SessionActivityState
    from core.models.models import ModelRegistry
    from core.projects import ProjectStore, RuntimeAgent
    from core.providers.providers import ProviderRegistry
    from core.runs import ChatRunManager
    from core.sessions import SessionAddress, SessionStatusSnapshot
else:
    ModelRegistry = Any
    ProjectStore = Any
    ProviderRegistry = Any
    RuntimeAgent = Any

_LOGGER = get_logger("chat.status")

STATUS_PLACEHOLDER = "—"

# Reported "actual" reasoning state for a model steered by a thinking toggle or a
# token budget rather than an effort ladder: there is no effort level to show, so
# ``/status`` reports whether reasoning is on or off for the selection.
REASONING_STATE_ON = "on"
REASONING_STATE_OFF = "off"

# ``/status`` wording of a wire profile status other than ``verified``, which
# names its verification date instead.
_WIRE_STATUS_TEXT = {
    "configured": "configured, unverified",
    "inferred": "inferred from defaults, unverified",
}

# Runtime-wired seam: Agent -> the provider-neutral reasoning decision a request
# with its thinking effort carries on the Connection its Model resolves to, or
# ``None`` when the Model cannot resolve to one. Resolving the Connection reads
# credential state, so callers run it off the Event Loop.
ReasoningRenderDescriber = Callable[[RuntimeAgent], ReasoningIntent | None]
_STATUS_TIME_FORMAT = "%Y-%m-%d %H:%M:%S %Z"
_CACHE_PERCENT_SCALE = 100
_CACHE_HIT_RATE_DECIMALS = 1
_STATUS_MODEL_DISPLAY_OVERRIDE: ContextVar[str | None] = ContextVar(
    "status_model_display_override",
    default=None,
)

type ActivityStateLookup = Callable[[SessionAddress], SessionActivityState]


@dataclass(frozen=True)
class StatusActivity:
    """Published Session activity and its independently observed active Run."""

    activity: ActivityName | None
    run_id: str | None
    created_at: str | None
    updated_at: str | None


@dataclass(frozen=True)
class StatusModelDetails:
    """Model facts needed to render a status reply.

    ``reasoning_levels`` is the model's effective effort ladder (empty when the
    model has no feed ladder), ``reasoning_control`` its wire control kind
    (``levels`` / ``on_off`` / ``budget`` / ``None``), and ``reasoning_budget_max``
    the max thinking-token budget for a ``budget`` model (``None`` when unknown).
    Together they let ``resolve_actual_thinking_effort`` report the *actual*
    reasoning sent on the wire — a snapped effort for a ladder, ``on``/``off`` for
    a toggle, or the rendered token budget for a budget model.

    The ``recommended_*`` and ``provider_default_*`` sampling values feed
    ``resolve_status_sampling`` so the temperature and top_p lines report the
    resolved value with its source rather than only the configured agent field.
    """

    display_name: str | None
    reasoning_levels: tuple[str, ...] = ()
    reasoning_control: str | None = None
    reasoning_budget_max: int | None = None
    recommended_temperature: float | None = None
    provider_default_temperature: float | None = None
    recommended_top_p: float | None = None
    provider_default_top_p: float | None = None


@dataclass(frozen=True)
class StatusSampling:
    """The rendered temperature and top_p lines, each with its source."""

    temperature: str
    top_p: str


@dataclass(frozen=True)
class StatusWireProfile:
    """Wire profile of the Connection the Agent's Model resolves to.

    ``connection_id`` is the ``provider:connection[:account]`` id chat uses,
    ``status`` is ``verified`` / ``configured`` / ``inferred``, ``verified_at``
    the date a verified profile was checked, and ``learned`` what live traffic
    showed for the Model on that Connection.
    """

    connection_id: str
    status: str
    verified_at: str | None
    learned: ObservedFacts


# Runtime-wired seam: Agent -> the wire profile of the Connection its Model
# resolves to as chat resolves it, or ``None`` when it resolves to none.
WireProfileDescriber = Callable[[RuntimeAgent], StatusWireProfile | None]

# Runtime-wired seam: Agent -> the Context capacity a Run of the Agent budgets
# against on the route its Model resolves to (``ChatLoop.context_capacity``), or
# ``None`` for an unknown Model.
ContextWindowResolver = Callable[[RuntimeAgent], Awaitable[int | None]]


class _WireProfileOmitted(Enum):
    """Default of the status renderers' ``wire_profile``: the report has no wire lines."""

    OMITTED = "omitted"


@dataclass(frozen=True)
class StatusSessionFacts:
    """Small persisted Session projection needed by the status renderer.

    ``context_usage`` is the Session's Context projection, the same value
    ``chat.history`` and the Run events carry.
    """

    first_message_at: str | None
    user_message_count: int
    latest_assistant_usage: dict[str, Any] | None
    session_usage: dict[str, Any]
    context_usage: dict[str, Any] | None


def resolve_status_model_details(
    agent: RuntimeAgent | None,
    models: ModelRegistry | None,
    providers: ProviderRegistry | None = None,
) -> StatusModelDetails:
    """Resolve model facts for status output from the model registry.

    Returns display name, the effective reasoning-effort ladder and sampling
    defaults. A missing agent/registry/model yields empty details so status
    rendering degrades to placeholders instead of failing.
    """
    if agent is None or models is None:
        return StatusModelDetails(display_name=None)

    provider_id, model_id = _parse_registry_model_key(agent.model)
    if provider_id is None or model_id is None:
        return StatusModelDetails(display_name=None)

    try:
        model = models.get(provider_id, model_id)
    except KeyError:
        _LOGGER.warning(
            "Model registry entry missing for %r/%r while building status",
            provider_id,
            model_id,
        )
        return StatusModelDetails(display_name=None)
    except Exception:
        _LOGGER.error(
            "Failed model registry lookup for %r/%r while building status",
            provider_id,
            model_id,
            exc_info=True,
        )
        return StatusModelDetails(display_name=None)

    provider_config = _status_provider_config(providers, provider_id)
    return StatusModelDetails(
        display_name=model.name,
        reasoning_levels=tuple(model.capabilities.reasoning.levels),
        reasoning_control=model.capabilities.reasoning.control,
        reasoning_budget_max=model.capabilities.reasoning.budget_max,
        recommended_temperature=model.recommended_temperature,
        provider_default_temperature=_provider_default_number(provider_config, "temperature"),
        recommended_top_p=model.recommended_top_p,
        provider_default_top_p=_provider_default_number(provider_config, "top_p"),
    )


async def resolve_status_context_window(
    agent: RuntimeAgent | None, context_window_resolver: ContextWindowResolver | None
) -> int | None:
    """The window the ``Context usage`` line shows when the projection records none.

    The Context capacity a Run of the Agent budgets against on the route its
    Model resolves to (``context_window_resolver``), so the line matches the
    indicator. ``None`` without an Agent or resolver, or when resolving fails.
    """
    if agent is None or context_window_resolver is None:
        return None
    try:
        return await context_window_resolver(agent)
    except Exception:
        _LOGGER.warning("Failed to resolve the Context window for %s", agent.model, exc_info=True)
        return None


def _provider_default_number(provider_config: Any, key: str) -> float | None:
    """Read a numeric provider-config ``defaults`` entry, None when absent."""

    defaults = getattr(provider_config, "defaults", None)
    if not isinstance(defaults, Mapping):
        return None
    value = defaults.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _status_provider_config(providers: ProviderRegistry | None, provider_id: str) -> Any:
    """Return the ProviderConfig for the read-side window default, or None."""
    if providers is None:
        return None
    try:
        return providers.get(provider_id)
    except KeyError, AttributeError:
        return None


def resolve_status_project_label(
    projects: ProjectStore | None,
    project_id: str | None,
) -> str | None:
    """Return a display label for the Project a Session works in, ``None`` for none.

    A Session working in its Agent's Workspace (``project_id is None``) has no
    Project, so status renders the placeholder. A Project resolves its display
    name as ``"<display name> (<id>)"``; it degrades to the bare id when the
    store is absent or the Project can't be loaded (a removed Project) — the
    stable id is still informative.
    """
    if project_id is None:
        return None
    if projects is None:
        return project_id
    try:
        project = projects.get(project_id)
    except Exception:
        _LOGGER.warning(
            "Failed to load project %r while building status reply",
            project_id,
            exc_info=True,
        )
        return project_id
    return f"{project.display_name} ({project_id})"


def resolve_actual_thinking_effort(
    selected_effort: str | None,
    reasoning_levels: tuple[str, ...],
    reasoning_control: str | None = None,
    reasoning_budget_max: int | None = None,
) -> str | None:
    """Return the reasoning actually sent on the wire for the selected effort.

    Declared-control fallback for when no adapter render description is
    available: reuses :func:`resolve_reasoning_intent` — the same policy the
    adapters render — so the report follows the Model DB's declared control.
    The wire-truthful path is :func:`resolve_reported_thinking_effort`, which
    asks the adapter directly.

    * ``levels`` control (or any non-empty ladder): the snapped effort level.
    * ``budget`` control: ``"on (<N> tokens)"`` — the rendered token budget,
      scaled by ``reasoning_budget_max`` when seeded (else the absolute ladder).
    * ``on_off`` control: ``"on"`` / ``"off"``.
    * Otherwise ``None`` (no effort selected, or no ladder/control to report —
      the adapter then applies its own floor, which is not visible here).
    """
    intent = resolve_reasoning_intent(
        supported=True,
        control=reasoning_control,
        levels=reasoning_levels,
        effort=selected_effort,
        budget_max=reasoning_budget_max,
        max_tokens=None,
    )
    return _render_actual_thinking_effort(intent)


def _render_actual_thinking_effort(intent: ReasoningIntent) -> str | None:
    """Render a provider-neutral reasoning intent as the ``/status`` line value."""
    if intent.kind == REASONING_INTENT_DEFAULT:
        return None
    if intent.kind == REASONING_INTENT_OFF:
        return REASONING_STATE_OFF
    if intent.kind == REASONING_INTENT_ON:
        return REASONING_STATE_ON
    if intent.kind == REASONING_INTENT_BUDGET:
        return f"{REASONING_STATE_ON} ({intent.budget_tokens:,} tokens)"
    return intent.effort_level


def resolve_reported_thinking_effort(
    *,
    agent: RuntimeAgent | None,
    models: ModelRegistry | None,
    model_details: StatusModelDetails,
    describe_render: ReasoningRenderDescriber | None = None,
) -> str | None:
    """Resolve the reported "Actual model thinking effort" — wire truth first.

    Prefers the wire profile's render description of the Connection the
    Agent's Model resolves to (wired by the runtime): what a request with the
    selected effort would actually carry. When no describer is wired, or the
    Model cannot resolve to a Connection, falls back to the declared-control
    rendering (:func:`resolve_actual_thinking_effort`).
    """
    if agent is None or models is None:
        return None
    if describe_render is not None:
        try:
            intent = describe_render(agent)
        except Exception:
            _LOGGER.warning(
                "Failed to describe reasoning render for %s", agent.model, exc_info=True
            )
            intent = None
        if intent is not None:
            return _render_actual_thinking_effort(intent)
    return resolve_actual_thinking_effort(
        agent.thinking_effort,
        model_details.reasoning_levels,
        model_details.reasoning_control,
        model_details.reasoning_budget_max,
    )


def resolve_status_sampling(
    agent: RuntimeAgent | None,
    model_details: StatusModelDetails,
) -> StatusSampling:
    """Render the temperature and top_p a request sends, each with its source.

    Chat sends the Agent's configured value; without one, a Custom Provider's
    configured default goes out, else nothing and the Provider's own default
    applies. A known Model recommendation is only named, never sent.
    Adapter-level sampling drops (active thinking, sampling-free models) are
    wire policy and stay invisible here.
    """
    return StatusSampling(
        temperature=_sampling_status(
            agent.temperature if agent is not None else None,
            model_details.provider_default_temperature,
            model_details.recommended_temperature,
        ),
        top_p=_sampling_status(
            agent.top_p if agent is not None else None,
            model_details.provider_default_top_p,
            model_details.recommended_top_p,
        ),
    )


def _sampling_status(
    configured: float | None, provider_default: float | None, recommended: float | None
) -> str:
    if configured is not None:
        return f"{configured:g} (agent)"
    if provider_default is not None:
        return f"{provider_default:g} (provider config)"
    if recommended is not None:
        return f"provider default (Model recommends {recommended:g})"
    return "provider default"


def resolve_status_wire_profile(
    agent: RuntimeAgent | None,
    describe_wire_profile: WireProfileDescriber | None,
) -> StatusWireProfile | None:
    """Return the wire profile of the Agent's Connection, ``None`` when unavailable."""
    if agent is None or describe_wire_profile is None:
        return None
    try:
        return describe_wire_profile(agent)
    except Exception:
        _LOGGER.warning("Failed to describe the wire profile for %s", agent.model, exc_info=True)
        return None


def build_status_reply(
    agent: RuntimeAgent | None,
    messages: list[ChatMessage] | StatusSessionFacts,
    context_window: int | None,
    started_at: datetime | None,
    model_display_name: str | None,
    activity: StatusActivity | None = None,
    actual_thinking_effort: str | None = None,
    project_label: str | None = None,
    sampling_status: StatusSampling | None = None,
    timezone: tzinfo | None = None,
    wire_profile: StatusWireProfile | None | _WireProfileOmitted = _WireProfileOmitted.OMITTED,
) -> str:
    """Build status text while applying an optional model-display override."""
    with _STATUS_MODEL_DISPLAY_OVERRIDE.set(model_display_name):
        return build_status_text(
            agent,
            messages,
            context_window,
            started_at,
            activity,
            actual_thinking_effort=actual_thinking_effort,
            project_label=project_label,
            sampling_status=sampling_status,
            timezone=timezone,
            wire_profile=wire_profile,
        )


def build_status_text(
    agent: RuntimeAgent | None,
    messages: list[ChatMessage] | StatusSessionFacts,
    context_window: int | None,
    started_at: datetime | None,
    activity: StatusActivity | None = None,
    actual_thinking_effort: str | None = None,
    project_label: str | None = None,
    sampling_status: StatusSampling | None = None,
    timezone: tzinfo | None = None,
    wire_profile: StatusWireProfile | None | _WireProfileOmitted = _WireProfileOmitted.OMITTED,
) -> str:
    """Build human-readable status text for the current session and runtime state.

    ``actual_thinking_effort`` is what reaches the wire after the model's ladder
    snaps the agent's selection (see :func:`resolve_actual_thinking_effort`); it
    is rendered alongside the selected effort so the two can differ visibly.
    ``sampling_status`` is the resolved temperature and top_p with their sources
    (see :func:`resolve_status_sampling`); without it the lines degrade to the
    configured agent values alone.
    ``project_label`` names the Project the Session works in (``None`` for a
    Session working in its Agent's Workspace, rendered as the placeholder).
    ``wire_profile`` describes the Connection the Model resolves to (see
    :class:`StatusWireProfile`), ``None`` rendering the placeholder when nothing
    resolves; learned wire facts get a line only when any exist. Left out, the
    text has no wire profile lines: the user's ``/status`` passes it, while the
    status Tool does not, because Agents cannot act on wire profiles.
    """
    now_utc = datetime.now(UTC)
    now_local = now_utc.astimezone(timezone)

    if agent is None:
        agent_summary = STATUS_PLACEHOLDER
        model_display = STATUS_PLACEHOLDER
        fallback_models = STATUS_PLACEHOLDER
        selected_thinking_effort = STATUS_PLACEHOLDER
        temperature = STATUS_PLACEHOLDER
        top_p = STATUS_PLACEHOLDER
    else:
        model_string = agent.model.strip() or STATUS_PLACEHOLDER
        agent_summary = f"{agent.name} ({model_string})"
        model_display = _STATUS_MODEL_DISPLAY_OVERRIDE.get() or _model_display_name(model_string)
        fallback_models = ", ".join(agent.fallback_models) or STATUS_PLACEHOLDER
        selected_thinking_effort = _thinking_effort_text(agent.thinking_effort)
        if sampling_status is not None:
            temperature, top_p = sampling_status.temperature, sampling_status.top_p
        else:
            temperature = _sampling_text(agent.temperature)
            top_p = _sampling_text(agent.top_p)

    actual_thinking_effort_text = _actual_thinking_effort_text(actual_thinking_effort)
    facts = messages if isinstance(messages, StatusSessionFacts) else status_session_facts(messages)
    context_usage = _context_usage_text_from_facts(facts, context_window)
    last_request_cache = _last_request_cache_text_from_facts(facts)
    session_cache = _session_cache_text_from_facts(facts)
    session_started = _session_started_text_from_facts(facts, now_utc, timezone)
    turn_count = _turn_count_text_from_facts(facts)
    app_uptime = _app_uptime_text(started_at, now_utc)
    activity_name = activity.activity if activity is not None else None
    active_run = (activity.run_id or "none") if activity is not None else STATUS_PLACEHOLDER
    run_created_at = activity.created_at if activity is not None else None
    run_updated_at = activity.updated_at if activity is not None else None

    lines = [
        f"Agent: {agent_summary}",
        f"Project: {project_label or STATUS_PLACEHOLDER}",
        f"Model display name: {model_display}",
        f"Fallback models: {fallback_models}",
        f"Selected thinking effort: {selected_thinking_effort}",
        f"Actual model thinking effort: {actual_thinking_effort_text}",
        f"Temperature: {temperature}",
        f"Top P: {top_p}",
        *_wire_profile_lines(wire_profile),
        f"Activity: {activity_name or STATUS_PLACEHOLDER}",
        f"Active Run: {active_run}",
        f"Run created at: {run_created_at or STATUS_PLACEHOLDER}",
        f"Run updated at: {run_updated_at or STATUS_PLACEHOLDER}",
        f"Context usage: {context_usage}",
        f"Last request cache: {last_request_cache}",
        f"Session cache: {session_cache}",
        f"Session started: {session_started}",
        f"Turn count: {turn_count}",
        f"App uptime: {app_uptime}",
        f"Current time: {now_local.strftime(_STATUS_TIME_FORMAT)}",
    ]
    return "\n".join(lines)


def resolve_status_activity(
    chat_runs: ChatRunManager,
    address: SessionAddress,
    activity_state: ActivityStateLookup | None,
) -> StatusActivity:
    """Read the published activity and the active Run for the same Session."""
    activity = activity_state(address).state if activity_state is not None else None
    run = chat_runs.active_run(
        agent_id=address.agent_id, session_id=address.session_id, project_id=address.project_id
    )
    return StatusActivity(
        activity=activity,
        run_id=run.id if run is not None else None,
        created_at=run.created_at if run is not None else None,
        updated_at=run.updated_at if run is not None else None,
    )


def _model_display_name(model_string: str) -> str:
    _, model_id = _parse_registry_model_key(model_string)
    if model_id is None:
        return STATUS_PLACEHOLDER
    return model_id


def _thinking_effort_text(value: str | None) -> str:
    if value is None:
        return "default"
    return value.strip() or "default"


def _actual_thinking_effort_text(value: str | None) -> str:
    """Render the snapped wire effort, or a placeholder when it is not resolvable.

    ``None`` means there is nothing to report: no effort was selected (provider
    default) or the model exposes no ladder to snap against (the adapter floor is
    not visible here). The selected-effort line still shows the agent's choice.
    """
    if not value:
        return STATUS_PLACEHOLDER
    return value


def _wire_profile_lines(wire_profile: StatusWireProfile | None | _WireProfileOmitted) -> list[str]:
    if isinstance(wire_profile, _WireProfileOmitted):
        return []
    if wire_profile is None:
        return [f"Wire profile: {STATUS_PLACEHOLDER}"]
    status = _WIRE_STATUS_TEXT.get(wire_profile.status, wire_profile.status)
    if wire_profile.status == "verified" and wire_profile.verified_at:
        status = f"verified on {wire_profile.verified_at}"
    lines = [f"Wire profile: {status} (Connection {wire_profile.connection_id})"]
    learned = _learned_wire_facts_text(wire_profile.learned)
    if learned:
        lines.append(f"Learned wire facts: {learned}")
    return lines


def _learned_wire_facts_text(facts: ObservedFacts) -> str:
    parts: list[str] = []
    if facts.reasoning_field:
        parts.append(f"reasoning arrives in {facts.reasoning_field}")
    elif facts.reasoning_returned:
        parts.append("reasoning is returned")
    if facts.rejected_parameters:
        parts.append(f"rejected parameters: {', '.join(facts.rejected_parameters)}")
    if facts.exclusive_parameters:
        groups = ", ".join(
            " or ".join(group.split(EXCLUSIVE_GROUP_SEPARATOR))
            for group in facts.exclusive_parameters
        )
        parts.append(f"only one of: {groups}")
    if facts.rejected_efforts:
        parts.append(f"rejected reasoning efforts: {', '.join(facts.rejected_efforts)}")
    if facts.off_ignored:
        parts.append("reasoning off is ignored, so effort none sends the lowest level")
    if facts.effort_updates_rejected:
        parts.append("effort updates are rejected, so an effort change costs the prompt cache")
    if facts.max_output_tokens is not None:
        parts.append(f"output limit: {facts.max_output_tokens} tokens")
    if facts.context_window is not None:
        parts.append(f"context window: {facts.context_window} tokens")
    return "; ".join(parts)


def _sampling_text(value: float | None) -> str:
    if value is None:
        return "provider default"
    return f"{value:g}"


def _parse_registry_model_key(model_string: str) -> tuple[str | None, str | None]:
    normalized_model = _strip_pinned_connection_suffix(model_string.strip())
    provider_id, separator, model_id = normalized_model.partition("/")
    if not provider_id or not separator or not model_id:
        return None, None
    return provider_id, model_id


def _strip_pinned_connection_suffix(model_string: str) -> str:
    base_model, separator, _connection_id = model_string.rpartition("::")
    if separator and base_model:
        return base_model
    return model_string


def _context_usage_text_from_facts(facts: StatusSessionFacts, context_window: int | None) -> str:
    projection = facts.context_usage
    if projection is None:
        return STATUS_PLACEHOLDER
    tokens = _coerce_non_negative_int(projection.get("tokens"))
    if tokens is None:
        return STATUS_PLACEHOLDER
    # Prefer the window the projection names: the one its Context fills.
    recorded = _coerce_int(projection.get("context_window"))
    if recorded is not None and recorded > 0:
        context_window = recorded
    if context_window is None or context_window <= 0:
        return STATUS_PLACEHOLDER
    return f"{tokens} / {context_window}"


def _turn_count_text_from_facts(facts: StatusSessionFacts) -> str:
    if facts.first_message_at is None:
        return STATUS_PLACEHOLDER
    return str(facts.user_message_count)


def status_session_facts(messages: list[ChatMessage]) -> StatusSessionFacts:
    """Build the status read model from an already available in-memory transcript."""
    latest_usage = _latest_assistant_usage(messages)
    return StatusSessionFacts(
        first_message_at=messages[0].timestamp if messages else None,
        user_message_count=sum(1 for message in messages if message.role == "user"),
        latest_assistant_usage=None if latest_usage is None else dict(latest_usage),
        session_usage=aggregate_session_usage(messages),
        context_usage=latest_session_context_usage(messages),
    )


def status_session_facts_from_snapshot(snapshot: SessionStatusSnapshot) -> StatusSessionFacts:
    """Build the status read model from a persisted Session status snapshot.

    Projecting the Context estimates the messages after its anchor, so callers
    run this off the Event Loop.
    """
    return StatusSessionFacts(
        first_message_at=snapshot.first_message_at,
        user_message_count=snapshot.user_message_count,
        latest_assistant_usage=snapshot.latest_assistant_usage,
        session_usage=snapshot.session_usage,
        context_usage=latest_session_context_usage(list(snapshot.context_messages)),
    )


def _latest_assistant_usage(messages: list[ChatMessage]) -> dict[str, Any] | None:
    for message in reversed(messages):
        if message.role == "assistant" and isinstance(message.usage, dict):
            return message.usage
    return None


def _last_request_cache_text_from_facts(facts: StatusSessionFacts) -> str:
    usage = facts.latest_assistant_usage
    if usage is None:
        return STATUS_PLACEHOLDER
    return _cache_text_from_usage(usage)


def _session_cache_text_from_facts(facts: StatusSessionFacts) -> str:
    if facts.first_message_at is None:
        return STATUS_PLACEHOLDER
    return _cache_text_from_usage(facts.session_usage)


def _cache_text_from_usage(usage: dict[str, Any]) -> str:
    """Format cache figures; a counter the usage does not report counts as zero."""
    return _format_cache_data(
        (
            _coerce_non_negative_int(usage.get("input_tokens")) or 0,
            _coerce_non_negative_int(usage.get("cache_read_tokens")) or 0,
            _coerce_non_negative_int(usage.get("cache_write_tokens")) or 0,
        )
    )


def _format_cache_data(cache_data: tuple[int, int, int]) -> str:
    input_tokens, cache_read_tokens, cache_write_tokens = cache_data
    return (
        f"read {cache_read_tokens} / {input_tokens} "
        f"({_cache_hit_rate_text(cache_read_tokens, input_tokens)} hit), "
        f"write {cache_write_tokens}"
    )


def _cache_hit_rate_text(cache_read_tokens: int, input_tokens: int) -> str:
    if input_tokens <= 0:
        return STATUS_PLACEHOLDER
    hit_rate = cache_read_tokens / input_tokens * _CACHE_PERCENT_SCALE
    return f"{hit_rate:.{_CACHE_HIT_RATE_DECIMALS}f}%"


def _session_started_text_from_facts(
    facts: StatusSessionFacts, now_utc: datetime, timezone: tzinfo | None
) -> str:
    if facts.first_message_at is None:
        return STATUS_PLACEHOLDER

    parsed_timestamp = _parse_utc_timestamp(facts.first_message_at)
    if parsed_timestamp is None:
        return STATUS_PLACEHOLDER

    local_started = parsed_timestamp.astimezone(timezone)
    age_text = _format_duration(now_utc - parsed_timestamp)
    return f"{local_started.strftime(_STATUS_TIME_FORMAT)} ({age_text} ago)"


def _app_uptime_text(started_at: datetime | None, now_utc: datetime) -> str:
    if started_at is None:
        return STATUS_PLACEHOLDER
    started_at_utc = _to_utc(started_at)
    return _format_duration(now_utc - started_at_utc)


def _to_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_utc_timestamp(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _coerce_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return int(stripped)
        except ValueError:
            return None
    return None


def _coerce_non_negative_int(value: object) -> int | None:
    coerced = _coerce_int(value)
    if coerced is None or coerced < 0:
        return None
    return coerced


def _format_duration(delta: timedelta) -> str:
    total_seconds = max(0, int(delta.total_seconds()))
    days, remainder = divmod(total_seconds, 86_400)
    hours, remainder = divmod(remainder, 3_600)
    minutes, seconds = divmod(remainder, 60)

    parts: list[str] = []
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0 or days > 0:
        parts.append(f"{hours}h")
    if minutes > 0 or hours > 0 or days > 0:
        parts.append(f"{minutes}m")
    parts.append(f"{seconds}s")
    return " ".join(parts)
