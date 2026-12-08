"""Policy-driven compaction engine for provider-neutral chat Context."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from core.chat import (
    compaction_projection_without_active_skills,
    effective_compaction_messages,
    latest_compaction_checkpoint,
    project_compaction_messages,
    system_reminder_request_message,
)
from core.chat.messages import (
    COMPACTION_SKILL_NOTE_PREFIX,
    COMPACTION_SUMMARY_END_MARKER,
    COMPACTION_SUMMARY_NOTE_PREFIX,
    TOOL_RESULT_COMPACTED_FIELD,
    ChatMessage,
    JsonObject,
    compaction_user_quote_text,
)
from core.chat.messages import COMPACTION_USER_QUOTE_PREFIX as COMPACTION_USER_QUOTE_PREFIX
from core.chat.wire_shaping import (
    SYSTEM_REMINDER_CLOSE_TAG,
    SYSTEM_REMINDER_OPEN_TAG,
    model_facing_request,
    notes_missing_from_request,
    route_effort,
)
from core.compaction._estimates import (
    _history_tokens,
    _model_request_input_budget,
    _request_estimator,
)
from core.compaction._model_request import _send_streaming_model_request
from core.compaction._overflow import OVERFLOW_SUMMARY_NOTICE
from core.compaction._tail import (
    _is_compaction_checkpoint_note,
    _is_compaction_summary_note,
    _is_compaction_user_quote,
    _plan_working_tail,
)
from core.compaction._tail_types import TAIL_FLOOR_PERCENT as TAIL_FLOOR_PERCENT
from core.compaction._tail_types import TAIL_SOFT_LIMIT_PERCENT as TAIL_SOFT_LIMIT_PERCENT
from core.compaction._tail_types import RequestTokenEstimator as RequestTokenEstimator
from core.compaction._workers import COMPACTION_WORKERS
from core.compaction.errors import (
    CompactionError as CompactionError,
)
from core.compaction.errors import (
    CompactionInsufficientReclaimError as CompactionInsufficientReclaimError,
)
from core.models.pricing import TokenPricing, price_usage
from core.providers.adapter import request_input_budget, session_request_context
from core.providers.providers import RequestInput
from core.secrets.agent_secrets import EMPTY_MASKER, SecretMasker
from core.sessions import (
    SessionAddress,
    current_skill_activation_contents,
    is_effort_change_note,
    is_prompt_block_change_note,
    is_skill_context_note,
    is_tool_change_note,
)
from core.settings.normalizers import normalize_compaction_policy

if TYPE_CHECKING:
    from core.chat import EffortState
    from core.usage import UsageRecorder


TRIGGER_CONTEXT_RATIO = "context_ratio"
TRIGGER_INPUT_TOKENS = "input_tokens"
STRATEGY_SUMMARY_TAIL = "summary_tail"
STRATEGY_CONTINUATION = "continuation"
COMPACTION_POLICY_META_KEY = "compaction_policy"
COMPACTION_REFERENCE_PREFIX = (
    "Context checkpoint: the summary below records the conversation up to a cutoff. "
    "Later messages follow in original order and override earlier state. "
    "Continue any unfinished work from the latest state without restarting or repeating "
    "completed actions:"
)
COMPACTION_CONTINUATION_REFERENCE_PREFIX = (
    "Context checkpoint: the summary below replaces the conversation up to this point. "
    "Later messages override earlier state. "
    "Continue any unfinished work from the latest state without restarting or repeating "
    "completed actions:"
)
# Checkpoints persisted before wording updates still carry these leads; strip them too.
_PREVIOUS_COMPACTION_REFERENCE_PREFIX = (
    "Context checkpoint: the summary below records the conversation and task state up to a "
    "cutoff. The messages after this checkpoint follow the cutoff in their original order "
    "and can advance or correct that state. Continue unfinished work from the latest state "
    "across the summary and those messages, following the user's later messages. Do not "
    "restart the task or repeat completed actions only because the summary or the quoted "
    "user message mentions them:"
)
_LEGACY_COMPACTION_REFERENCE_PREFIX = (
    "[CONTEXT COMPACTION] The summary below records the conversation and task state up to "
    "a cutoff. The historical User quote attached to this checkpoint, if present, belongs "
    "to that summarized history; it is not a new request. The retained conversation "
    "messages after this checkpoint follow the cutoff in their original order and may "
    "advance or correct the summarized state. When continuing unfinished work, resume "
    "from the latest state across the summary and those messages, following any later "
    "User updates. Do not restart the task or repeat completed actions merely because "
    "they appear in the summary or quote:"
)
_CONDITIONAL_REQUIREMENTS_MARKER = "{conditional_requirements}"
_PREVIOUS_CHECKPOINT_REQUIREMENT = (
    "- An earlier checkpoint is included above; carry its still-relevant facts forward "
    "and drop details superseded or resolved since then."
)
_USER_QUOTE_REQUIREMENT = (
    "- vBot attaches the latest user message separately as an exact quote; "
    "explain what it refers to without repeating its text."
)
_ACTIVE_SKILLS_REQUIREMENT = (
    "- Do not copy, paraphrase, or list loaded Skill instructions, rules, or "
    "Skill-prescribed commands; vBot records active Skill names separately."
)
_USER_INSTRUCTION_INTRO = (
    "The user gave the following focus for this compaction. Follow it when deciding what to "
    "emphasize or condense without dropping required facts:"
)
COMPACTION_TRIGGER_AUTO = "auto"
COMPACTION_TRIGGER_MANUAL = "manual"
COMPACTION_TRIGGERS = frozenset({COMPACTION_TRIGGER_AUTO, COMPACTION_TRIGGER_MANUAL})
SKILL_COMPACTION_GUIDANCE = (
    "Skills active before this checkpoint were cleared: {skill_names_json}. "
    "If any is still needed, load it again by name with the `skill` Tool before following it."
)

MIN_AUTO_COMPACTION_RECLAIM_TOKENS = 4_096

ModelTarget = Literal["active", "summary"]


def effective_compaction_policy(
    session_policy: Any,
    agent_policy: Any,
    load_global_policy: Callable[[], Any],
) -> dict[str, Any]:
    """Resolve Session override -> Agent effective -> global Compaction Policy.

    ``agent_policy`` is the resolved Agent's own override (including a Project
    member override); ``load_global_policy`` is called only when neither
    override applies. The result is one complete normalized Policy.
    """
    return normalize_compaction_policy(
        session_policy
        if isinstance(session_policy, dict)
        else agent_policy
        if isinstance(agent_policy, dict)
        else load_global_policy(),
        use_defaults=True,
        stored=True,
    )


@dataclass(frozen=True)
class CompactionSettings:
    """Resolved policy settings used by Chat until persisted policy resolution lands."""

    auto: bool = True
    threshold: float = 0.8
    tail_tokens: int = 15_000
    summary_model: str | None = None
    trigger: str = TRIGGER_CONTEXT_RATIO
    trigger_tokens: int = 100_000
    max_input_tokens: int | None = None
    strategy: str = STRATEGY_SUMMARY_TAIL


@dataclass(frozen=True)
class CompactionTriggerContext:
    """Measured input available to a Trigger."""

    input_tokens: int
    context_window: int


class CompactionTrigger(Protocol):
    """Decides whether one resolved Policy should compact now."""

    def should_compact(
        self, context: CompactionTriggerContext, settings: CompactionSettings
    ) -> bool:
        """Return whether the Strategy should execute."""


class ContextRatioTrigger:
    """Trigger at a Model Context fraction or its optional absolute cap."""

    def should_compact(
        self, context: CompactionTriggerContext, settings: CompactionSettings
    ) -> bool:
        if context.context_window <= 0:
            return False
        ratio_reached = (context.input_tokens / context.context_window) >= settings.threshold
        cap_reached = (
            settings.max_input_tokens is not None
            and context.input_tokens >= settings.max_input_tokens
        )
        return ratio_reached or cap_reached


class InputTokensTrigger:
    """Trigger at an absolute input-token count."""

    def should_compact(
        self, context: CompactionTriggerContext, settings: CompactionSettings
    ) -> bool:
        return context.input_tokens >= settings.trigger_tokens


@dataclass(frozen=True)
class CompactionPlan:
    """One Strategy result: zero or one Model call and one ordered projection."""

    model_messages: tuple[JsonObject, ...] | None
    model_target: ModelTarget
    before_summary: tuple[ChatMessage, ...] = ()
    after_summary: tuple[ChatMessage, ...] = ()
    summary_text: str = ""
    user_quote: ChatMessage | None = None
    compacted_token_count: int = 0


@dataclass(frozen=True)
class CompactionContext:
    """Current effective Context supplied to a Strategy."""

    messages: tuple[ChatMessage, ...]
    request_messages: tuple[JsonObject, ...]
    previous_compacted_token_count: int
    instruction: str | None
    storage: Any
    # Counts request messages for the active Model, corrected like Chat's
    # Context accounting, so every count here is in the Session's Context unit.
    estimate_request_tokens: RequestTokenEstimator
    trigger: str = COMPACTION_TRIGGER_AUTO
    server_files: bool = True
    has_previous_checkpoint: bool = False
    has_active_skills: bool = False

    def history_tokens(self, messages: Sequence[ChatMessage]) -> int:
        """Count *messages* as the active request sends them, in the Context unit.

        A message the Projection rewrites, such as a digested Skill Result, is
        not what the request sends under its id, so it counts as rendered.
        """
        return _history_tokens(
            messages,
            self.request_messages,
            self.estimate_request_tokens,
            canonical_history=self.messages,
            server_files=self.server_files,
        )


@dataclass(frozen=True)
class _PreparedCompaction:
    plan: CompactionPlan
    context: CompactionContext
    strategy_id: str
    active_skill_names: tuple[str, ...]


class CompactionStrategy(Protocol):
    """Builds one CompactionPlan without performing Model I/O."""

    id: str

    def plan(self, context: CompactionContext, settings: CompactionSettings) -> CompactionPlan:
        """Return the single-call-or-less Context transformation plan."""


def find_tail_boundary(messages: list[ChatMessage], tail_tokens: int) -> str:
    """Return the canonical boundary of the bounded chronological Tail suffix."""

    return _plan_working_tail(
        [message for message in messages if not message.programmatic], tail_tokens
    ).boundary_id


class SummarizationStrategy:
    """Summarize an exact provider-request prefix and retain one safe canonical tail."""

    id = STRATEGY_SUMMARY_TAIL

    def plan(self, context: CompactionContext, settings: CompactionSettings) -> CompactionPlan:
        messages = list(context.messages)
        if not messages:
            raise CompactionError("Cannot compact an empty Context")
        tail_plan = _plan_working_tail(
            messages,
            settings.tail_tokens,
            request_messages=context.request_messages,
            estimate_tail_tokens=context.estimate_request_tokens,
            server_files=context.server_files,
        )
        head = messages[: tail_plan.boundary_index]
        request_prefix = _request_prefix_before_tail(
            context.request_messages,
            tail_plan.request_start,
        )
        uncovered = _notes_outside_request(head, request_prefix, server_files=context.server_files)
        user_quote = _summary_user_quote(head, tail_plan.retained_messages)
        prompt = _build_compaction_instruction(
            context.storage.read_prompt_fragment("compaction.md"),
            context.instruction,
            has_previous_checkpoint=context.has_previous_checkpoint,
            has_user_quote=user_quote is not None,
            has_active_skills=context.has_active_skills,
        )
        if not prompt:
            raise CompactionError("Compaction System Reminder must render as one request message")
        return CompactionPlan(
            model_messages=(
                *request_prefix,
                system_reminder_request_message(prompt),
            ),
            model_target="summary",
            after_summary=(*uncovered, *tail_plan.retained_messages),
            user_quote=user_quote,
            compacted_token_count=(
                context.previous_compacted_token_count
                + context.history_tokens(_summarized_messages(head, uncovered))
            ),
        )


class ContinuationStrategy:
    """Cache-preserving compaction that continues the active request verbatim."""

    id = STRATEGY_CONTINUATION

    def plan(self, context: CompactionContext, settings: CompactionSettings) -> CompactionPlan:
        del settings
        if not context.request_messages:
            raise CompactionError("Continuation compaction requires an active request Context")
        base_instruction = context.storage.read_prompt_fragment(
            "compaction-continuation-manual.md"
            if context.trigger == COMPACTION_TRIGGER_MANUAL
            else "compaction-continuation.md"
        ).strip()
        reminder = _build_compaction_instruction(
            base_instruction,
            context.instruction,
            has_previous_checkpoint=context.has_previous_checkpoint,
            has_active_skills=context.has_active_skills,
        )
        model_messages = (
            *context.request_messages,
            system_reminder_request_message(reminder),
        )
        messages = list(context.messages)
        uncovered = _notes_outside_request(
            messages, context.request_messages, server_files=context.server_files
        )
        retained = project_compaction_messages(messages, [])
        newly_compacted = context.history_tokens(_summarized_messages(messages, uncovered))
        return CompactionPlan(
            model_messages=tuple(model_messages),
            model_target="active",
            after_summary=uncovered,
            # The last unconsumed Tool batch still follows this checkpoint on replay.
            compacted_token_count=(
                context.previous_compacted_token_count
                + max(0, newly_compacted - context.history_tokens(retained))
            ),
        )


class CompactionService:
    """Registry-backed Engine that executes and validates one Strategy plan."""

    def __init__(
        self,
        strategies: tuple[CompactionStrategy, ...] | CompactionStrategy | None = None,
        triggers: dict[str, CompactionTrigger] | None = None,
        *,
        pricing_lookup: Callable[[str], TokenPricing | None] | None = None,
        usage_recorder: UsageRecorder | None = None,
        secret_masker: Callable[[SessionAddress], SecretMasker] | None = None,
    ) -> None:
        self._pricing_lookup = pricing_lookup
        self._usage_recorder = usage_recorder
        # Masks known Secret values in every Compaction request.
        self._secret_masker = secret_masker or (lambda _address: EMPTY_MASKER)
        if strategies is None:
            resolved_strategies: tuple[CompactionStrategy, ...] = (
                SummarizationStrategy(),
                ContinuationStrategy(),
            )
        elif isinstance(strategies, tuple):
            resolved_strategies = strategies
        else:
            resolved_strategies = (strategies,)
        self._strategies = {strategy.id: strategy for strategy in resolved_strategies}
        self._triggers = triggers or {
            TRIGGER_CONTEXT_RATIO: ContextRatioTrigger(),
            TRIGGER_INPUT_TOKENS: InputTokensTrigger(),
        }

    def should_auto_compact(
        self,
        input_tokens: int,
        context_window: int,
        threshold: float,
        *,
        settings: CompactionSettings | None = None,
    ) -> bool:
        """Evaluate the resolved Policy Trigger."""
        resolved = settings or CompactionSettings(threshold=threshold)
        trigger = self._triggers.get(resolved.trigger)
        if trigger is None:
            raise CompactionError(f"Unknown compaction trigger: {resolved.trigger}")
        return trigger.should_compact(
            CompactionTriggerContext(input_tokens=input_tokens, context_window=context_window),
            resolved,
        )

    def has_new_compactable_context(
        self,
        messages: list[ChatMessage],
        settings: CompactionSettings,
        *,
        request_messages: list[JsonObject] | None = None,
        active_adapter: Any | None = None,
        active_model_id: str | None = None,
        minimum_reclaim_tokens: int = 0,
        estimate_factor: float = 1.0,
        server_files: bool = True,
    ) -> bool:
        """Return whether automatic Compaction has new Context worth a Model call.

        Summary+Tail needs a non-summary Head before the Tail boundary. Continuation
        replaces the whole effective Context with a new summary, so it needs content
        added since the latest checkpoint, and that content must be able to reclaim
        *minimum_reclaim_tokens*: the new summary is assumed to be no smaller than
        the checkpoint notes it replaces, so only the later content can be reclaimed.
        Without either, the call is skipped instead of paying for a checkpoint that
        the reclaim floor would discard.
        """

        strategy = self._strategies.get(settings.strategy)
        if strategy is None:
            raise CompactionError(f"Unknown compaction strategy: {settings.strategy}")
        effective = effective_compaction_messages(messages)
        if not effective:
            return False
        estimate = _request_estimator(active_adapter, active_model_id, estimate_factor)
        request = tuple(request_messages) if request_messages is not None else None
        if strategy.id != STRATEGY_SUMMARY_TAIL:
            new_context = [
                message for message in effective if not _is_compaction_checkpoint_note(message)
            ]
            if not new_context:
                return False
            retained = project_compaction_messages(effective, [])
            reclaimable = _history_tokens(
                new_context,
                request or (),
                estimate,
                canonical_history=effective,
                server_files=server_files,
            )
            reclaimable -= _history_tokens(
                retained,
                request or (),
                estimate,
                canonical_history=effective,
                server_files=server_files,
            )
            return reclaimable >= max(minimum_reclaim_tokens, 1)
        try:
            tail_plan = _plan_working_tail(
                effective,
                settings.tail_tokens,
                request_messages=request,
                estimate_tail_tokens=estimate,
                server_files=server_files,
            )
        except CompactionError:
            return False
        compactable_prefix = effective[: tail_plan.boundary_index]
        return any(not _is_compaction_checkpoint_note(message) for message in compactable_prefix)

    async def compact(
        self,
        messages: list[ChatMessage],
        *,
        session_address: SessionAddress,
        prompt_cache_affinity_id: str,
        working_project_id: str | None = None,
        session_generation_id: str | None = None,
        summary_adapter: Any,
        summary_model_id: str,
        storage: Any,
        settings: CompactionSettings,
        instruction: str | None = None,
        request_messages: list[JsonObject] | None = None,
        trigger: str = COMPACTION_TRIGGER_AUTO,
        active_adapter: Any | None = None,
        active_model_id: str | None = None,
        active_tools: list[JsonObject] | None = None,
        active_thinking_effort: str | None = None,
        active_effort: EffortState | None = None,
        model_shell_name: str | None = None,
        server_files: bool = True,
        minimum_reclaim_tokens: int = 0,
        estimate_factor: float = 1.0,
        active_context: RequestInput | None = None,
        summary_model_reference: str | None = None,
        active_model_reference: str | None = None,
        run_id: str | None = None,
        owner_name: str | None = None,
        group_id: str | None = None,
    ) -> ChatMessage:
        """Execute one Strategy plan with bounded request recovery and return its checkpoint.

        *estimate_factor* corrects local estimates for the active Model and
        *active_context* is Chat's Context of *request_messages* with
        *active_tools* (its measurement plus the corrected change), when known.
        The Model request's input budget builds on them like a Chat request's,
        and every image-free attempt with measured input teaches the target
        Model's input estimate calibration, as a Chat step does.
        """
        if trigger not in COMPACTION_TRIGGERS:
            raise CompactionError(f"Unknown compaction trigger: {trigger}")
        if minimum_reclaim_tokens < 0:
            raise CompactionError("minimum_reclaim_tokens cannot be negative")
        try:
            prepared = await COMPACTION_WORKERS.run(
                self._prepare_compaction,
                messages,
                storage=storage,
                settings=settings,
                instruction=instruction,
                trigger=trigger,
                server_files=server_files,
                request_messages=request_messages,
                estimate_request_tokens=_request_estimator(
                    active_adapter, active_model_id, estimate_factor
                ),
            )
            plan = prepared.plan
            response: JsonObject | None = None
            model_call: JsonObject | None = None
            if plan.model_messages is not None:
                adapter, model_id = _plan_model_target(
                    plan,
                    summary_adapter=summary_adapter,
                    summary_model_id=summary_model_id,
                    active_adapter=active_adapter,
                    active_model_id=active_model_id,
                )
                same_target = adapter is active_adapter and model_id == active_model_id
                # Internal task, not the agent's voice: no sampling parameters,
                # so the Provider's own defaults apply. On the active target the
                # Run's reasoning setting stays (``active_effort``, else the
                # Agent's), because a changed setting renders a different prompt
                # and loses the Run's Provider prompt cache.
                request_options: dict[str, Any] = {"model_id": model_id}
                request_options.update(
                    session_request_context(
                        adapter,
                        session_address,
                        working_project_id=working_project_id,
                        lineage_id=prompt_cache_affinity_id,
                        generation_id=session_generation_id,
                        kind="compaction",
                    )
                )

                def project(
                    masker: SecretMasker,
                ) -> tuple[list[JsonObject], list[JsonObject], JsonObject]:
                    shaped, tools = _prepare_compaction_model_request(
                        plan,
                        active_tools,
                        strip_reasoning=not same_target,
                        masker=masker,
                        shell_name=model_shell_name,
                    )
                    shaped, effort = route_effort(
                        active_effort if same_target else None,
                        shaped,
                        adapter=adapter,
                        model_id=model_id,
                        fallback=active_thinking_effort if same_target else "",
                    )
                    return shaped, tools, effort

                current_masker = await COMPACTION_WORKERS.run(self._secret_masker, session_address)
                model_messages, model_tools, effort_options = await COMPACTION_WORKERS.run(
                    project, current_masker
                )

                def refresh_projection() -> tuple[list[JsonObject], list[JsonObject]] | None:
                    nonlocal current_masker
                    masker = self._secret_masker(session_address)
                    if masker is current_masker:
                        return None
                    current_masker = masker
                    fresh_messages, fresh_tools, _ = project(masker)
                    return fresh_messages, fresh_tools

                request_options.update(effort_options)
                if active_tools is not None:
                    request_options["tools"] = model_tools
                reference = (
                    summary_model_reference
                    if plan.model_target == "summary"
                    else active_model_reference
                )
                model_input = await COMPACTION_WORKERS.run(
                    _model_request_input_budget,
                    adapter,
                    model_id,
                    model_messages,
                    request_options.get("tools"),
                    factor=(
                        estimate_factor if same_target else self._input_estimate_factor(reference)
                    ),
                    planned=plan.model_messages,
                    active_request=request_messages or (),
                    active_context=active_context if same_target else None,
                )
                try:
                    with request_input_budget(model_id, model_input.budget):
                        response = await _send_streaming_model_request(
                            adapter,
                            model_messages,
                            request_options,
                            refresh_projection=refresh_projection,
                            usage_recorder=self._usage_recorder,
                            model_reference=reference,
                            input_estimate=model_input.estimated,
                            estimate_factor=(
                                estimate_factor
                                if same_target
                                else self._input_estimate_factor(reference)
                            ),
                            session_address=session_address,
                            run_id=run_id,
                            owner_name=owner_name,
                            group_id=group_id,
                        )
                except CompactionError as error:
                    error.model = reference or model_id
                    raise
                except Exception as error:
                    raise CompactionError(
                        f"Compaction failed: {error}", model=reference or model_id
                    ) from error
                usage = dict(response.get("usage") or {})
                pricing = (
                    self._pricing_lookup(reference) if self._pricing_lookup and reference else None
                )
                if "cost" not in usage:
                    usage["cost"] = price_usage(usage, pricing)
                model_call = {"model": reference, "usage": usage}
            checkpoint = await COMPACTION_WORKERS.run(
                _finalize_compaction,
                prepared,
                response=response,
                minimum_reclaim_tokens=minimum_reclaim_tokens,
            )
            if model_call is not None:
                checkpoint = replace(
                    checkpoint, usage={**(checkpoint.usage or {}), "model_call": model_call}
                )
            return checkpoint
        except CompactionError:
            raise
        except Exception as exc:
            raise CompactionError(f"Compaction failed: {exc}") from exc

    def _input_estimate_factor(self, model_reference: str | None) -> float:
        """Return the input estimate correction of another target's Model."""
        if self._usage_recorder is None or model_reference is None:
            return 1.0
        return self._usage_recorder.input_estimate_factor(model_reference)

    def _prepare_compaction(
        self,
        messages: list[ChatMessage],
        *,
        storage: Any,
        settings: CompactionSettings,
        instruction: str | None,
        request_messages: list[JsonObject] | None,
        estimate_request_tokens: RequestTokenEstimator,
        trigger: str = COMPACTION_TRIGGER_AUTO,
        server_files: bool = True,
    ) -> _PreparedCompaction:
        """Build and validate the sync Strategy plan inside the Compaction pool."""
        strategy = self._strategies.get(settings.strategy)
        if strategy is None:
            raise CompactionError(f"Unknown compaction strategy: {settings.strategy}")
        effective = effective_compaction_messages(messages)
        checkpoint = latest_compaction_checkpoint(messages)
        active_skill_names = tuple(current_skill_activation_contents(messages))
        context = CompactionContext(
            messages=tuple(effective),
            request_messages=tuple(dict(message) for message in request_messages or []),
            previous_compacted_token_count=_previous_compacted_token_count(checkpoint),
            instruction=instruction,
            storage=storage,
            estimate_request_tokens=estimate_request_tokens,
            trigger=trigger,
            server_files=server_files,
            has_previous_checkpoint=checkpoint is not None,
            has_active_skills=bool(active_skill_names),
        )
        plan = strategy.plan(context, settings)
        _validate_plan(plan)
        return _PreparedCompaction(
            plan=plan,
            context=context,
            strategy_id=strategy.id,
            active_skill_names=active_skill_names,
        )


def _prepare_compaction_model_request(
    plan: CompactionPlan,
    tools: Sequence[JsonObject] | None,
    *,
    strip_reasoning: bool,
    masker: SecretMasker,
    shell_name: str | None = None,
) -> tuple[list[JsonObject], list[JsonObject]]:
    """Return the Model-facing messages and Tools of one Compaction request."""
    if plan.model_messages is None:
        raise CompactionError("Compaction plan has no Model request")
    model_messages = [dict(message) for message in plan.model_messages]
    if strip_reasoning:
        _strip_assistant_reasoning_fields(model_messages)
    return model_facing_request(model_messages, list(tools or []), masker, shell_name=shell_name)


def _finalize_compaction(
    prepared: _PreparedCompaction,
    *,
    response: JsonObject | None,
    minimum_reclaim_tokens: int,
) -> ChatMessage:
    """Extract the canonical summary, validate the Projection, and estimate reclaim."""
    plan = prepared.plan
    summary = plan.summary_text
    if response is not None:
        summary = _summary_body(_extract_summary_text(response))
        if not summary:
            raise CompactionError("Summary response contained no summary text")
        if response.get("_compaction_omitted_exchanges"):
            summary = f"{OVERFLOW_SUMMARY_NOTICE}\n\n{summary}"
    if summary:
        if prepared.strategy_id == STRATEGY_SUMMARY_TAIL:
            summary = _reference_summary(summary)
        elif prepared.strategy_id == STRATEGY_CONTINUATION:
            summary = _reference_summary(summary, prefix=COMPACTION_CONTINUATION_REFERENCE_PREFIX)
    projection = [*plan.before_summary]
    if summary:
        projection.append(ChatMessage.note(f"{COMPACTION_SUMMARY_NOTE_PREFIX}{summary}"))
    if plan.user_quote is not None:
        projection.append(plan.user_quote)
    projection.extend(plan.after_summary)
    # Tool-change notes belong to the ending prompt epoch: the next epoch's
    # Tool pin lists every Tool they announced.
    projection = compaction_projection_without_active_skills(
        [message for message in projection if not _is_epoch_bound_note(message)],
        source_messages=prepared.context.messages,
    )
    if prepared.active_skill_names:
        guidance = SKILL_COMPACTION_GUIDANCE.format(
            skill_names_json=json.dumps(
                list(prepared.active_skill_names),
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        projection = _append_compaction_skill_guidance(projection, guidance)
    _validate_projection(projection)
    context = prepared.context
    if minimum_reclaim_tokens > 0:
        effective = project_compaction_messages(context.messages, projection)
        reclaimed_tokens = context.history_tokens(context.messages) - context.history_tokens(
            effective
        )
        if reclaimed_tokens < minimum_reclaim_tokens:
            raise CompactionInsufficientReclaimError(
                "Compaction projection reclaimed "
                f"{max(0, reclaimed_tokens)} tokens; "
                f"minimum is {minimum_reclaim_tokens}"
            )
    return ChatMessage.compaction_checkpoint(
        summary=summary,
        projection=projection,
        compacted_token_count=plan.compacted_token_count,
        policy=prepared.strategy_id,
        strategy=prepared.strategy_id,
    )


def _is_epoch_bound_note(message: ChatMessage) -> bool:
    """Whether *message* belongs to the prompt epoch a checkpoint ends; no Projection keeps it."""
    return (
        (
            message.role == "note"
            and isinstance(message.content, str)
            and message.content.startswith(COMPACTION_SKILL_NOTE_PREFIX)
        )
        or is_tool_change_note(message)
        or is_prompt_block_change_note(message)
        or is_effort_change_note(message)
    )


def carry_notes_into_checkpoint(
    checkpoint: ChatMessage, appended: Sequence[ChatMessage]
) -> ChatMessage | None:
    """Return *checkpoint* with the notes appended since its snapshot kept after its Tail.

    An automatic Compaction calls the Summary Model outside the Session write
    lock, so other writers may append notes after the snapshot it summarized.
    A checkpoint committed after such notes would push them behind its
    Projection and out of the live Context. Plain notes need no summary and
    stay verbatim, exactly like the Tail. ``None`` means *appended* holds any
    other entry, or a note of the ending prompt epoch: the summary no longer
    describes the Session, so the checkpoint must be discarded.
    """
    if not all(
        message.role == "note"
        and not _is_epoch_bound_note(message)
        and not is_skill_context_note(message)
        for message in appended
    ):
        return None
    if not appended:
        return checkpoint
    carried = replace(
        checkpoint,
        projection=[*(checkpoint.projection or []), *(message.to_dict() for message in appended)],
    )
    carried.validate()
    return carried


def _append_compaction_skill_guidance(
    projection: list[ChatMessage],
    guidance: str,
) -> list[ChatMessage]:
    guided = list(projection)
    summary_index = next(
        (index for index, message in enumerate(guided) if _is_compaction_summary_note(message)),
        None,
    )
    if summary_index is None:
        return guided
    guided.insert(
        summary_index + 1,
        ChatMessage.note(f"{COMPACTION_SKILL_NOTE_PREFIX}{guidance}"),
    )
    return guided


def _summary_user_quote(
    head: list[ChatMessage], tail: tuple[ChatMessage, ...]
) -> ChatMessage | None:
    """Carry one exact historical User quote without reopening hidden history."""
    if any(message.role == "user" for message in tail):
        return None
    for message in reversed(head):
        if message.role == "user":
            return ChatMessage.note(compaction_user_quote_text(message.to_dict()))
        if _is_compaction_user_quote(message):
            return message
    return None


def _notes_outside_request(
    messages: list[ChatMessage], request_messages: Sequence[JsonObject], *, server_files: bool
) -> tuple[ChatMessage, ...]:
    """Return the notes of *messages* that the summarized request never showed the Model.

    Other writers append notes after the live request was built; the summary
    cannot cover them, so the checkpoint keeps them verbatim instead of hiding
    them. The previous checkpoint's own notes are never carried twice.
    """
    return tuple(
        note
        for note in notes_missing_from_request(
            messages, request_messages, server_files=server_files
        )
        if not _is_compaction_checkpoint_note(note)
    )


def _summarized_messages(
    messages: list[ChatMessage], uncovered: tuple[ChatMessage, ...]
) -> list[ChatMessage]:
    """Return the newly summarized part of *messages*, without checkpoint or carried notes."""
    carried = {id(note) for note in uncovered}
    return [
        message
        for message in messages
        if id(message) not in carried and not _is_compaction_checkpoint_note(message)
    ]


def _plan_model_target(
    plan: CompactionPlan,
    *,
    summary_adapter: Any,
    summary_model_id: str,
    active_adapter: Any | None,
    active_model_id: str | None,
) -> tuple[Any, str]:
    if plan.model_target == "summary":
        return summary_adapter, summary_model_id
    if active_adapter is None or not active_model_id:
        raise CompactionError("Continuation compaction requires the active Model target")
    return active_adapter, active_model_id


def _validate_plan(plan: CompactionPlan) -> None:
    if (
        plan.model_messages is None
        and not plan.summary_text
        and not (plan.before_summary or plan.after_summary)
    ):
        raise CompactionError("Compaction plan cannot produce an empty Context")
    if plan.model_messages is not None and not plan.model_messages:
        raise CompactionError("Compaction Model request cannot be empty")
    if plan.compacted_token_count < 0:
        raise CompactionError("Compacted token count cannot be negative")


def _validate_projection(messages: list[ChatMessage]) -> None:
    pending: set[str] = set()
    for message in messages:
        if message.role in {"note", "run_summary", "agent_takeover", "error"}:
            continue
        if message.role == "assistant":
            if pending:
                raise CompactionError("Compaction projection splits an unresolved Tool cycle")
            pending = {call.id for call in message.tool_calls or []}
            continue
        if message.role == "tool":
            if message.tool_call_id not in pending:
                raise CompactionError("Compaction projection contains an orphan Tool result")
            pending.remove(cast(str, message.tool_call_id))
            continue
        if pending:
            raise CompactionError("Compaction projection splits an unresolved Tool cycle")
    if pending:
        raise CompactionError("Compaction projection ends inside a Tool cycle")


def _request_prefix_before_tail(
    request_messages: tuple[JsonObject, ...],
    request_start: int | None,
) -> tuple[JsonObject, ...]:
    """Slice the already-built provider request immediately before the Tail."""

    if not request_messages or request_start is None:
        raise CompactionError("Summary+Tail compaction requires an active request Context")
    return tuple(dict(item) for item in request_messages[:request_start])


def _summary_body(summary: str) -> str:
    """Return the Model's summary without framing or delimiters it copied from its request."""

    body = _strip_outer_system_reminder_tags(summary)
    for prefix in (
        COMPACTION_REFERENCE_PREFIX,
        COMPACTION_CONTINUATION_REFERENCE_PREFIX,
        _PREVIOUS_COMPACTION_REFERENCE_PREFIX,
        _LEGACY_COMPACTION_REFERENCE_PREFIX,
    ):
        if body.startswith(prefix):
            body = body.removeprefix(prefix).lstrip()
    if body.endswith(COMPACTION_SUMMARY_END_MARKER):
        body = body.removesuffix(COMPACTION_SUMMARY_END_MARKER).rstrip()
    return _strip_outer_system_reminder_tags(body)


def _reference_summary(body: str, *, prefix: str = COMPACTION_REFERENCE_PREFIX) -> str:
    """Frame the cutoff and continuation semantics of one historical summary."""

    return f"{prefix}\n{body}\n{COMPACTION_SUMMARY_END_MARKER}"


def _strip_outer_system_reminder_tags(summary: str) -> str:
    """Discard reminder delimiters copied from the summary request boundary."""

    lines = summary.strip().splitlines()
    while lines and lines[0].strip() == SYSTEM_REMINDER_OPEN_TAG:
        lines.pop(0)
    while lines and lines[-1].strip() == SYSTEM_REMINDER_CLOSE_TAG:
        lines.pop()
    return "\n".join(lines).strip()


def _strip_assistant_reasoning_fields(messages: list[JsonObject]) -> None:
    """Remove Provider-owned reasoning state before a different Model target."""

    for message in messages:
        if message.get("role") != "assistant":
            continue
        message.pop("reasoning", None)
        message.pop("reasoning_meta", None)
        message.pop("reasoning_scope", None)


def is_compacted_tool_result_content(content: Any) -> bool:
    """Recognize a deterministic Tool Result digest in a checkpoint."""

    if not isinstance(content, str):
        return False
    try:
        parsed = json.loads(content)
    except TypeError, ValueError:
        return False
    return isinstance(parsed, dict) and parsed.get(TOOL_RESULT_COMPACTED_FIELD) is True


def _previous_compacted_token_count(checkpoint: ChatMessage | None) -> int:
    if checkpoint is None or not isinstance(checkpoint.usage, dict):
        return 0
    count = checkpoint.usage.get("compacted_token_count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return 0
    return count


def _build_compaction_instruction(
    prompt_fragment: str,
    instruction: str | None = None,
    *,
    has_previous_checkpoint: bool = False,
    has_user_quote: bool = False,
    has_active_skills: bool = False,
) -> str:
    extra_bullets: list[str] = []
    if has_previous_checkpoint:
        extra_bullets.append(_PREVIOUS_CHECKPOINT_REQUIREMENT)
    if has_user_quote:
        extra_bullets.append(_USER_QUOTE_REQUIREMENT)
    if has_active_skills:
        extra_bullets.append(_ACTIVE_SKILLS_REQUIREMENT)

    body = prompt_fragment.strip()
    if _CONDITIONAL_REQUIREMENTS_MARKER in body:
        replacement = ("\n".join(extra_bullets) + "\n") if extra_bullets else ""
        body = body.replace(_CONDITIONAL_REQUIREMENTS_MARKER, replacement)
        sections = [body]
    else:
        sections = [body]
        if extra_bullets:
            sections.append("\n".join(extra_bullets))
    if instruction and instruction.strip():
        sections.append(
            f"{_USER_INSTRUCTION_INTRO}\n<user_instruction>\n{instruction.strip()}\n</user_instruction>"
        )
    return "\n\n".join(section for section in sections if section)


def _extract_summary_text(response: dict[str, Any]) -> str:
    content = response.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()
    if isinstance(content, list):
        chunks = [
            item if isinstance(item, str) else item.get("text", "")
            for item in content
            if isinstance(item, (str, dict))
        ]
        summary = "\n".join(chunk for chunk in chunks if isinstance(chunk, str) and chunk).strip()
        if summary:
            return summary
    raise CompactionError("Summary response did not include text content")
