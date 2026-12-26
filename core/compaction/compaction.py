"""Policy-driven compaction engine for provider-neutral chat Context."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Protocol

from core.chat import (
    effective_compaction_messages,
    latest_compaction_checkpoint,
)
from core.chat.messages import (
    COMPACTION_SKILL_NOTE_PREFIX as COMPACTION_SKILL_NOTE_PREFIX,
)
from core.chat.messages import (
    COMPACTION_SUMMARY_END_MARKER as COMPACTION_SUMMARY_END_MARKER,
)
from core.chat.messages import (
    COMPACTION_SUMMARY_NOTE_PREFIX as COMPACTION_SUMMARY_NOTE_PREFIX,
)
from core.chat.messages import COMPACTION_USER_QUOTE_PREFIX as COMPACTION_USER_QUOTE_PREFIX
from core.chat.messages import (
    TOOL_RESULT_COMPACTED_FIELD as TOOL_RESULT_COMPACTED_FIELD,
)
from core.chat.messages import (
    ChatMessage,
    JsonObject,
)
from core.chat.wire_shaping import (
    history_request_messages,
    model_facing_request,
    project_foreign_reasoning,
    route_effort,
)
from core.compaction._checkpoint import (
    COMPACTION_CONTINUATION_REFERENCE_PREFIX as COMPACTION_CONTINUATION_REFERENCE_PREFIX,
)
from core.compaction._checkpoint import (
    COMPACTION_REFERENCE_PREFIX as COMPACTION_REFERENCE_PREFIX,
)
from core.compaction._checkpoint import (
    SKILL_COMPACTION_GUIDANCE as SKILL_COMPACTION_GUIDANCE,
)
from core.compaction._checkpoint import (
    _previous_compacted_token_count,
    _summary_body,
    build_checkpoint,
)
from core.compaction._checkpoint import (
    can_carry_compaction_notes as can_carry_compaction_notes,
)
from core.compaction._checkpoint import (
    carry_notes_into_checkpoint as carry_notes_into_checkpoint,
)
from core.compaction._checkpoint import (
    compaction_summary_text as compaction_summary_text,
)
from core.compaction._checkpoint import (
    is_compacted_tool_result_content as is_compacted_tool_result_content,
)
from core.compaction._estimates import (
    _history_tokens,
    _model_request_input_budget,
    _request_estimator,
)
from core.compaction._model_request import (
    MODEL_REQUEST_TIMEOUT_SECONDS,
    _send_streaming_model_request,
)
from core.compaction._overflow import OVERFLOW_SUMMARY_NOTICE
from core.compaction._strategies import (
    _USER_INSTRUCTION_INTRO as _USER_INSTRUCTION_INTRO,
)
from core.compaction._strategies import (
    COMPACTION_TRIGGER_AUTO,
    COMPACTION_TRIGGERS,
    STRATEGY_SUMMARY_TAIL,
    TRIGGER_CONTEXT_RATIO,
    TRIGGER_INPUT_TOKENS,
    CompactionContext,
    CompactionPlan,
    CompactionSettings,
    CompactionStrategy,
    ContinuationStrategy,
    SummarizationStrategy,
    _notes_outside_request,
    _PreparedCompaction,
    _restored_head_batch,
    _summarized_messages,
    _validate_plan,
)
from core.compaction._strategies import (
    COMPACTION_TRIGGER_MANUAL as COMPACTION_TRIGGER_MANUAL,
)
from core.compaction._strategies import (
    STRATEGY_CONTINUATION as STRATEGY_CONTINUATION,
)
from core.compaction._strategies import (
    ModelTarget as ModelTarget,
)
from core.compaction._strategies import (
    find_tail_boundary as find_tail_boundary,
)
from core.compaction._tail import (
    _plan_working_tail,
)
from core.compaction._tail_types import TAIL_FLOOR_PERCENT as TAIL_FLOOR_PERCENT
from core.compaction._tail_types import TAIL_SOFT_LIMIT_PERCENT as TAIL_SOFT_LIMIT_PERCENT
from core.compaction._tail_types import RequestTokenEstimator
from core.compaction._workers import COMPACTION_WORKERS
from core.compaction.errors import (
    CompactionError,
)
from core.compaction.errors import (
    CompactionInsufficientReclaimError as CompactionInsufficientReclaimError,
)
from core.models.pricing import TokenPricing, price_usage
from core.providers.adapter import request_input_budget, session_request_context
from core.providers.errors import ProviderUsageLimitError
from core.providers.providers import RequestInput
from core.providers.reasoning import REASONING_REPLAY_NONE, ReasoningReplayPolicy
from core.providers.token_getter import RequestCredentialsChangedError, request_credentials
from core.secrets.agent_secrets import EMPTY_MASKER, SecretMasker
from core.sessions import (
    SessionAddress,
    current_skill_activation_contents,
)
from core.settings.normalizers import normalize_compaction_policy

if TYPE_CHECKING:
    from datetime import datetime

    from core.chat import EffortState
    from core.usage import UsageRecorder


COMPACTION_POLICY_META_KEY = "compaction_policy"
MIN_AUTO_COMPACTION_RECLAIM_TOKENS = 4_096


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
        ratio_reached = (
            context.context_window > 0
            and context.input_tokens / context.context_window >= settings.threshold
        )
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

    def _strategy(self, settings: CompactionSettings) -> CompactionStrategy:
        strategy = self._strategies.get(settings.strategy)
        if strategy is None:
            raise CompactionError(f"Unknown compaction strategy: {settings.strategy}")
        return strategy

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
        required_head_tokens: int = 0,
        estimate_factor: float = 1.0,
        server_files: bool = True,
    ) -> bool:
        """Return whether automatic Compaction has new Context worth a Model call.

        Summary+Tail needs new content in the Head beyond any restored Tool batch. Continuation
        replaces the whole effective Context with a new summary, so it needs content
        added since the latest checkpoint, and that content must be able to reclaim
        *minimum_reclaim_tokens*: the new summary is assumed to be no smaller than
        the checkpoint notes it replaces, so only the later content can be reclaimed.
        Without either, the call is skipped instead of paying for a checkpoint that
        the reclaim floor would discard.
        """

        strategy = self._strategy(settings)
        effective = effective_compaction_messages(messages)
        if not effective:
            return False
        estimate = _request_estimator(active_adapter, active_model_id, estimate_factor)
        request = tuple(request_messages) if request_messages is not None else None
        head = effective
        if strategy.id == STRATEGY_SUMMARY_TAIL:
            try:
                tail_plan = _plan_working_tail(
                    effective,
                    settings.tail_tokens,
                    request_messages=request,
                    estimate_tail_tokens=estimate,
                    server_files=server_files,
                    required_head_tokens=required_head_tokens,
                )
            except CompactionError:
                return False
            head = effective[: tail_plan.boundary_index]
            if request is not None:
                request = request[: tail_plan.request_start]
        # A note missing from the request stays verbatim in the Projection.
        # Timeline-only entries such as a completed Run summary send nothing.
        uncovered = (
            _notes_outside_request(head, request, server_files=server_files)
            if request is not None
            else ()
        )
        new_context = history_request_messages(
            _summarized_messages(head, uncovered),
            request or (),
            canonical_history=head,
            server_files=server_files,
        )
        if not new_context:
            return False
        restored = _restored_head_batch(effective, len(head))
        if strategy.id == STRATEGY_SUMMARY_TAIL:
            if not restored:
                return True
            # Only Continuation applies the reclaim floor before the Model call.
            minimum_reclaim_tokens = 0
        reclaimable = estimate(new_context) - _history_tokens(
            restored,
            request or (),
            estimate,
            canonical_history=effective,
            server_files=server_files,
        )
        return reclaimable >= max(minimum_reclaim_tokens, 1)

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
        required_head_tokens: int = 0,
        estimate_factor: float = 1.0,
        active_context: RequestInput | None = None,
        summary_model_reference: str | None = None,
        on_summary_usage_limit: Callable[[datetime], None] | None = None,
        summary_credentials_current: Callable[[], bool] | None = None,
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
                required_head_tokens=required_head_tokens,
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
                reference = (
                    summary_model_reference
                    if plan.model_target == "summary"
                    else active_model_reference
                )
                deadline: float | None = None

                async def request_from(
                    adapter: Any, model_id: str, reference: str | None
                ) -> JsonObject:
                    nonlocal deadline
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
                        foreign_policy = None
                        if not same_target:
                            foreign_policy = (
                                adapter.reasoning_replay_policy(model_id)
                                if adapter.supports_readable_reasoning_replay(model_id)
                                else REASONING_REPLAY_NONE
                            )
                        shaped, tools = _prepare_compaction_model_request(
                            plan,
                            active_tools,
                            foreign_policy=foreign_policy,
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

                    current_masker = await COMPACTION_WORKERS.run(
                        self._secret_masker, session_address
                    )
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
                    factor = (
                        estimate_factor if same_target else self._input_estimate_factor(reference)
                    )
                    model_input = await COMPACTION_WORKERS.run(
                        _model_request_input_budget,
                        adapter,
                        model_id,
                        model_messages,
                        request_options.get("tools"),
                        factor=factor,
                        planned=plan.model_messages,
                        active_request=request_messages or (),
                        active_context=active_context if same_target else None,
                    )
                    prior_deadline = deadline
                    if prior_deadline is None:
                        deadline = asyncio.get_running_loop().time() + MODEL_REQUEST_TIMEOUT_SECONDS
                    with request_input_budget(model_id, model_input.budget):
                        return await _send_streaming_model_request(
                            adapter,
                            model_messages,
                            request_options,
                            refresh_projection=refresh_projection,
                            usage_recorder=self._usage_recorder,
                            model_reference=reference,
                            input_estimate=model_input.estimated,
                            estimate_factor=factor,
                            deadline=prior_deadline,
                            session_address=session_address,
                            run_id=run_id,
                            owner_name=owner_name,
                            group_id=group_id,
                        )

                try:
                    try:
                        guard = (
                            summary_credentials_current if plan.model_target == "summary" else None
                        )
                        with request_credentials(guard):
                            response = await request_from(adapter, model_id, reference)
                    except (ProviderUsageLimitError, RequestCredentialsChangedError) as failure:
                        if (
                            isinstance(failure, ProviderUsageLimitError)
                            and plan.model_target == "summary"
                            and failure.resets_at is not None
                            and on_summary_usage_limit is not None
                        ):
                            on_summary_usage_limit(failure.resets_at)
                        # Rebuild once on the active Adapter even without a known reset.
                        if (
                            adapter is active_adapter
                            or active_adapter is None
                            or not active_model_id
                        ):
                            raise
                        model_id = active_model_id
                        reference = active_model_reference
                        response = await request_from(active_adapter, model_id, reference)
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
        required_head_tokens: int = 0,
    ) -> _PreparedCompaction:
        """Build and validate the sync Strategy plan inside the Compaction pool."""
        strategy = self._strategy(settings)
        effective = effective_compaction_messages(messages)
        checkpoint = latest_compaction_checkpoint(messages)
        context = CompactionContext(
            messages=tuple(effective),
            request_messages=tuple(dict(message) for message in request_messages or []),
            previous_compacted_token_count=_previous_compacted_token_count(checkpoint),
            instruction=instruction,
            storage=storage,
            estimate_request_tokens=estimate_request_tokens,
            trigger=trigger,
            server_files=server_files,
            required_head_tokens=required_head_tokens,
        )
        plan = strategy.plan(context, settings)
        _validate_plan(plan)
        active_skill_names = tuple(current_skill_activation_contents(messages))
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
    foreign_policy: ReasoningReplayPolicy | None,
    masker: SecretMasker,
    shell_name: str | None = None,
) -> tuple[list[JsonObject], list[JsonObject]]:
    """Return the Model-facing messages and Tools of one Compaction request."""
    if plan.model_messages is None:
        raise CompactionError("Compaction plan has no Model request")
    model_messages = []
    for original in plan.model_messages:
        message = dict(original)
        if foreign_policy is not None and message.get("role") == "assistant":
            project_foreign_reasoning(message, replay_policy=foreign_policy)
            if not (
                message.get("content") or message.get("tool_calls") or message.get("reasoning")
            ):
                continue
        model_messages.append(message)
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
    return build_checkpoint(
        prepared, summary=summary, minimum_reclaim_tokens=minimum_reclaim_tokens
    )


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
