"""Compaction-run orchestration executed inside the canonical Run lifecycle."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, cast

from core.chat import RequestState, checkpoint_ordinal, has_unconsumed_skill_activation
from core.chat.messages import JsonObject
from core.chat.usage import (
    ContextTarget,
    RequestContextEstimate,
    RequestContextUsage,
    aggregate_session_usage,
    checkpoint_context_usage,
    latest_context_window,
    latest_session_context_usage,
    projected_request_input,
)
from core.compaction.compaction import (
    COMPACTION_POLICY_META_KEY,
    COMPACTION_TRIGGER_MANUAL,
    MIN_AUTO_COMPACTION_RECLAIM_TOKENS,
    TRIGGER_INPUT_TOKENS,
    CompactionError,
    CompactionInsufficientReclaimError,
    CompactionSettings,
    can_carry_compaction_notes,
    carry_notes_into_checkpoint,
    effective_compaction_policy,
)
from core.compaction.errors import CompactionPromptChangedError
from core.performance import record_span, session_track
from core.providers.providers import RequestInput, context_capacity
from core.runs import (
    COMPACTION_ABORTED_EVENT,
    COMPACTION_COMPLETED_EVENT,
    COMPACTION_STARTED_EVENT,
)
from core.sessions import SessionAddress
from core.utils.errors import VBotError
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from core.chat.messages import ChatMessage
    from core.compaction import CompactionService
    from core.runs import Run
    from core.sessions import ChatSession, SessionReadCursor, TemporarySessionBinding


_LOGGER = get_logger("compaction.coordination")

# Commit attempts of one automatic checkpoint: each absorbs the notes that landed
# while the previous attempt was projecting the post-Compaction request.
AUTO_COMPACTION_COMMIT_ATTEMPTS = 3


def _compaction_pressure(
    target: ContextTarget,
    state: RequestState,
    default_effort: str | None,
    request_input: RequestInput,
    settings: CompactionSettings,
    *,
    context_window: int | None,
    input_limit: int | None,
    provider_overflow: bool = False,
) -> tuple[str | None, int]:
    """Apply the current route's hard limits to both automatic and manual Compaction."""
    effort = state.effort.current if state.effort is not None else default_effort
    reservation = target.adapter.minimum_output_tokens(target.model_id, effort)
    window_full = context_window is not None and request_input.tokens >= context_window
    reason = None
    if provider_overflow:
        reason = "provider_context_overflow"
    elif input_limit is not None and request_input.upper_bound > input_limit:
        reason = "input_limit"
    elif (
        context_window is not None
        and reservation > 0
        and request_input.upper_bound > context_window - reservation
    ):
        reason = "output_reservation"
    elif window_full and settings.trigger == TRIGGER_INPUT_TOKENS:
        # A fixed token trigger can exceed a newly selected Model's window.
        reason = "context_window"
    if not (reason or window_full) or settings.strategy != "summary_tail":
        return reason, 0

    # A fresh estimate needs room for its margin, prompt and Tool definitions.
    # An unknown remote limit still needs a nonempty Head even if the configured
    # Tail would cover the entire history.
    room = context_capacity(context_window, input_limit) if context_window else input_limit
    room = room or request_input.tokens
    if context_window is not None:
        room = min(room, context_window - reservation)
    return reason, max(
        1 if provider_overflow else MIN_AUTO_COMPACTION_RECLAIM_TOKENS,
        request_input.tokens - room + RequestInput.estimate(room).margin,
    )


@dataclass(frozen=True)
class SummaryTarget:
    """A Summary request's public Model identity and its Chat-owned quota observer."""

    adapter: Any
    model_id: str
    model_reference: str
    on_usage_limit: Callable[[datetime], None] | None = None
    credentials_current: Callable[[], bool] | None = None


class ManualCompactionRequest(Protocol):
    """Materialized Chat operation retained for one manual Compaction."""

    @property
    def request_state(self) -> RequestState: ...

    @property
    def request_inputs(self) -> object: ...

    @property
    def active_provider_id(self) -> str: ...

    @property
    def active_target(self) -> ContextTarget: ...

    @property
    def summary(self) -> SummaryTarget: ...


class CompactionRunHost(Protocol):
    """Complete Chat-owned request operation used by the coordinator."""

    @property
    def compaction_service(self) -> CompactionService | None:
        """Compaction service of the hosting loop; ``None`` disables Compaction."""
        ...

    @property
    def sessions(self) -> Any: ...

    @property
    def storage(self) -> Any: ...

    @property
    def models(self) -> Any: ...

    async def run_transform(self, function: Any, *args: Any, **kwargs: Any) -> Any: ...

    async def materialize_manual_request(
        self,
        run: Run,
        agent: Any,
        session: ChatSession,
        messages: list[ChatMessage],
        settings: CompactionSettings,
        *,
        temporary_binding: TemporarySessionBinding | None,
    ) -> ManualCompactionRequest: ...

    async def close_manual_request(self, request: Any) -> None: ...

    async def close_adapter(self, adapter: Any) -> None: ...

    async def finalize_checkpoint(
        self,
        checkpoint: ChatMessage,
        session_messages: list[ChatMessage],
        session: ChatSession,
    ) -> ChatMessage: ...

    async def prepare_manual_prompt_refresh(self, run: Run, agent: Any, request: Any) -> object: ...

    async def prepare_automatic_prompt_refresh(self, context: Any) -> object: ...

    async def commit_checkpoint(
        self,
        run: Run,
        session: ChatSession,
        checkpoint: ChatMessage,
        *,
        since: SessionReadCursor,
        prompt_refresh: object | None,
        request_state: RequestState,
    ) -> bool: ...

    async def commit_automatic_checkpoint(
        self,
        context: Any,
        checkpoint: ChatMessage,
        *,
        prompt_refresh: object | None,
        request_state: RequestState,
    ) -> bool: ...

    async def project_post_compaction_request(
        self,
        *,
        agent: Any,
        session: ChatSession,
        session_messages: list[ChatMessage],
        checkpoint: ChatMessage,
        context_tokens_before: int,
        request_inputs: object,
        prompt_refresh: object | None,
        active_target: Any,
        accounting: RequestContextUsage,
        live_request_messages: list[JsonObject] | None = None,
    ) -> tuple[ChatMessage, RequestState]: ...

    async def project_automatic_compaction_request(
        self,
        *,
        context: Any,
        target: Any,
        session_messages: list[ChatMessage],
        checkpoint: ChatMessage,
        context_tokens_before: int,
        prompt_refresh: object | None,
        live_request_messages: list[JsonObject] | None,
    ) -> tuple[ChatMessage, RequestState]: ...

    async def rebuild_after_stale_compaction(
        self,
        context: Any,
        target: Any,
        live_request_messages: list[JsonObject],
    ) -> RequestState: ...

    async def resolve_summary_adapter(
        self,
        target: Any,
        settings: CompactionSettings,
        *,
        excluded_accounts: frozenset[str],
    ) -> SummaryTarget: ...

    def resolve_context_window(self, agent: Any, target: Any) -> int | None: ...

    async def soft_compact(
        self, context: Any, target: Any, request_messages: list[JsonObject]
    ) -> RequestState | None: ...

    def context_accounting(self, messages: list[ChatMessage]) -> RequestContextUsage: ...


class CompactionRunCoordinator:
    """Runs manual and automatic Compaction against its host loop's seam.

    Stateless besides its two injected fields: every Run-scoped fact travels
    through the arguments, and loop-owned capabilities are reached through the
    :class:`CompactionRunHost` protocol instead of a ChatLoop import.
    """

    def __init__(
        self,
        *,
        host: CompactionRunHost,
    ) -> None:
        self._host = host

    async def execute_manual_run(
        self,
        run: Run,
        agent: Any,
        session: ChatSession,
        compaction_service: CompactionService,
        *,
        instruction: str | None,
        temporary_binding: TemporarySessionBinding | None = None,
    ) -> ChatMessage:
        """Execute one manual Compaction inside its canonical Run lifecycle.

        A temporary Agent uses its admitted binding to resolve permissions. Only
        the owner Session itself keeps the Extension's Session Tools and blocks.
        """
        session = session.for_run(run.id)
        request: Any | None = None
        announced = False
        committed = False
        # The divider appears at this emit; its visible duration ends when the
        # checkpoint is stamped below.
        compaction_started_perf = time.perf_counter()
        try:
            own_messages, messages, snapshot_cursor = await self._load_compaction_snapshot(
                run, session
            )
            context_usage = latest_session_context_usage(messages)
            if context_usage is not None:
                run.terminal_payload_extras["context_usage"] = context_usage
            announced = (
                run.emit(
                    COMPACTION_STARTED_EVENT,
                    {"context_usage": context_usage} if context_usage is not None else {},
                )
                is not None
            )
            settings = await self._host.run_transform(
                self._load_compaction_settings,
                agent,
                agent_id=run.agent_id,
                session_id=run.session_id,
                project_id=run.project_id,
            )
            try:
                request = await self._host.materialize_manual_request(
                    run,
                    agent,
                    session,
                    messages,
                    settings,
                    temporary_binding=temporary_binding,
                )
                prompt_cache_affinity_id = await self._host.run_transform(
                    self._host.sessions.prompt_cache_affinity_id,
                    session.address,
                )
                # The same rule as a Run: the Session's newest measurement plus the
                # corrected change of the exact request being compacted.
                target = request.active_target
                context_window = await self._host.run_transform(
                    self._host.resolve_context_window, agent, target
                )
                input_limit = target.adapter.input_token_limit(target.model_id)
                # Size the Tail against this target. The Session display still
                # names the Model of its last Assistant step until a new reply.
                accounting = self._host.context_accounting(messages)
                context_usage = await self._host.run_transform(
                    accounting.project,
                    request.request_state.messages,
                    target=request.active_target,
                    tools=request.request_state.tools,
                    scope=prompt_cache_affinity_id,
                    context_window=latest_context_window(messages),
                )
                run.terminal_payload_extras["context_usage"] = context_usage
                context_tokens_before = int(context_usage["tokens"])
                request_input = projected_request_input(context_usage)
                _, required_head_tokens = _compaction_pressure(
                    target,
                    request.request_state,
                    agent.thinking_effort,
                    request_input,
                    settings,
                    context_window=context_window,
                    input_limit=input_limit,
                )
                checkpoint = await compaction_service.compact(
                    messages,
                    session_address=session.address,
                    session_generation_id=session.generation_id,
                    run_id=run.id,
                    owner_name=(
                        run.execution_owner.extension if run.execution_owner is not None else None
                    ),
                    group_id=(
                        run.execution_owner.group_id if run.execution_owner is not None else None
                    ),
                    working_project_id=run.working_project_id,
                    prompt_cache_affinity_id=prompt_cache_affinity_id,
                    summary_adapter=request.summary.adapter,
                    summary_model_id=request.summary.model_id,
                    summary_model_reference=request.summary.model_reference,
                    on_summary_usage_limit=request.summary.on_usage_limit,
                    summary_credentials_current=request.summary.credentials_current,
                    storage=self._host.storage,
                    settings=settings,
                    instruction=instruction,
                    request_messages=request.request_state.messages,
                    trigger=COMPACTION_TRIGGER_MANUAL,
                    active_adapter=target.adapter,
                    active_model_id=target.model_id,
                    active_tools=request.request_state.tools,
                    active_thinking_effort=agent.thinking_effort,
                    active_effort=request.request_state.effort,
                    model_shell_name=request.request_state.model_shell_name,
                    server_files=request.request_state.model_shell_name is None,
                    estimate_factor=accounting.factor(request.active_target),
                    active_context=request_input,
                    required_head_tokens=required_head_tokens,
                    active_model_reference=f"{request.active_provider_id}/{target.model_id}",
                )
            finally:
                if request is not None:
                    await self._host.close_manual_request(request)

            checkpoint = await self._host.finalize_checkpoint(
                checkpoint,
                messages,
                session,
            )
            checkpoint = checkpoint.with_compaction_duration_ms(
                duration_ms=round((time.perf_counter() - compaction_started_perf) * 1000)
            )
            prompt_refresh: object | None = None
            try:
                prompt_refresh = await self._host.prepare_manual_prompt_refresh(run, agent, request)
            except CompactionPromptChangedError:
                raise
            except Exception:
                _LOGGER.warning(
                    "Prompt context refresh failed after manual Compaction (agent=%s session=%s)",
                    run.agent_id,
                    run.session_id,
                    exc_info=True,
                )
            checkpoint, projected_state = await self._host.project_post_compaction_request(
                agent=agent,
                session=session,
                session_messages=messages,
                checkpoint=checkpoint,
                context_tokens_before=context_tokens_before,
                request_inputs=request.request_inputs,
                prompt_refresh=prompt_refresh,
                active_target=request.active_target,
                accounting=accounting,
            )
            # A Stop during the commit still reports a stored checkpoint as completed.
            run.raise_if_cancelled()
            committed = await self._host.commit_checkpoint(
                run,
                session,
                checkpoint,
                since=snapshot_cursor,
                prompt_refresh=prompt_refresh,
                request_state=projected_state,
            )
            if not committed:
                run.raise_if_cancelled()
                raise CompactionError("Session context changed during Compaction. Please retry.")
            messages.append(checkpoint)
            own_messages.append(checkpoint)
            self._emit_compaction_completed(run, messages, checkpoint)
            _log_compaction_completed(
                run,
                checkpoint,
                trigger="manual",
                reason="command",
                input_tokens=context_tokens_before,
            )
            run.terminal_payload_extras["session_usage"] = aggregate_session_usage(own_messages)
            run.terminal_payload_extras["checkpoint_id"] = checkpoint.id
            return checkpoint
        except asyncio.CancelledError:
            if announced and not committed:
                self._emit_compaction_cancelled(run)
            raise
        except Exception:
            if not committed:
                run.emit(
                    COMPACTION_ABORTED_EVENT, {"reason": "failed"}, allow_after_cancel=announced
                )
            raise
        finally:
            record_span(
                "chat.compaction",
                compaction_started_perf,
                track=session_track(run.agent_id, run.session_id, run.project_id),
                name="compaction",
                args={"run_id": run.id, "trigger": "manual"},
            )

    async def _load_compaction_snapshot(
        self,
        run: Run,
        session: ChatSession,
    ) -> tuple[list[ChatMessage], list[ChatMessage], SessionReadCursor]:
        """Load the own audit and the current view in one snapshot, without racing an append."""
        session_address = SessionAddress(
            project_id=run.project_id, agent_id=run.agent_id, session_id=run.session_id
        )
        async with self._host.sessions.write_lock(session_address):
            snapshot = await session.load_since_async()
        if snapshot is None:
            raise AssertionError("A full Session snapshot must always produce a cursor")
        return list(snapshot.messages), list(snapshot.active_messages), snapshot.cursor

    async def maybe_auto_compact_state(
        self,
        context: Any,
        target: Any,
        usage: JsonObject | None,
        *,
        continuation_request_messages: list[JsonObject] | None = None,
        request_estimate: RequestContextEstimate | None = None,
        allow_continuation: bool = False,
        continue_same_run: bool = True,
        provider_overflow: bool = False,
        context_window: int | None = None,
        allow_soft: bool = False,
    ) -> RequestState:
        """Auto-compact when configured token thresholds are exceeded.

        With *allow_soft*, the Run's first request that needs no Compaction
        gets a soft compaction instead when its prompt cache went cold.
        """
        if context.request_state is None:
            raise AssertionError("Run request state must exist before Compaction")
        current_state = cast(RequestState, context.request_state)
        run = context.run
        agent = context.agent
        session = context.session
        messages = current_state.messages
        tools = current_state.tools
        if self._host.compaction_service is None:
            return current_state

        try:
            settings = await self._run_compaction_settings(context)
            forced = run.compaction_state == "pending"
            # A pending request comes from the user; otherwise a configured threshold fired.
            trigger, reason = ("manual", "requested") if forced else ("auto", settings.trigger)
            if not settings.auto and not forced:
                return await self._soft_compact(
                    context, target, current_state, continuation_request_messages, allow_soft
                )
            if settings.strategy == "continuation" and not allow_continuation:
                if forced and not continue_same_run:
                    run.emit(COMPACTION_ABORTED_EVENT, {"reason": "run_finished"})
                return current_state

            if context_window is None:
                context_window = await self._host.run_transform(
                    self._host.resolve_context_window, agent, target
                )
            input_limit = target.adapter.input_token_limit(target.model_id)
            capacity = (
                context_capacity(context_window, input_limit) if context_window else input_limit
            )
            if capacity is None and not provider_overflow:
                if forced:
                    run.emit(COMPACTION_ABORTED_EVENT, {"reason": "context_window_unavailable"})
                    return current_state
                # An uncatalogued Model can still reach an absolute token limit.
                if settings.trigger != TRIGGER_INPUT_TOKENS and settings.max_input_tokens is None:
                    return await self._soft_compact(
                        context, target, current_state, continuation_request_messages, allow_soft
                    )

            current_request_messages = continuation_request_messages or messages
            accounting = getattr(context, "context_usage", None) or RequestContextUsage()
            if request_estimate is not None:
                # Chat supplies this only with the exact completed continuation.
                # Calibration and the measurement anchor remain live at this boundary.
                effective_context_usage = accounting.project_prepared(
                    request_estimate, context_window=capacity
                )
            else:
                effective_context_usage = await self._host.run_transform(
                    accounting.project,
                    current_request_messages,
                    target=target,
                    tools=tools,
                    scope=context.prompt_cache_affinity_id,
                    context_window=capacity,
                )
            input_tokens = int(effective_context_usage["tokens"])
            run.terminal_payload_extras["context_usage"] = effective_context_usage

            should_compact = provider_overflow or self._host.compaction_service.should_auto_compact(
                input_tokens,
                capacity or 0,
                settings.threshold,
                settings=settings,
            )
            request_input = projected_request_input(effective_context_usage)
            limit_reason, required_head_tokens = _compaction_pressure(
                target,
                current_state,
                agent.thinking_effort,
                request_input,
                settings,
                context_window=context_window,
                input_limit=input_limit,
                provider_overflow=provider_overflow,
            )
            if limit_reason is not None:
                should_compact = True
                if not forced:
                    reason = limit_reason
            if not should_compact and not forced:
                return await self._soft_compact(
                    context, target, current_state, current_request_messages, allow_soft
                )
            # Only this Run appends through its snapshot, but out-of-band writers
            # (Notes, deliveries) may have advanced the Session; the delta brings the
            # snapshot current, and its cursor is what the checkpoint commit verifies.
            async with self._host.sessions.write_lock(session.address):
                appended = await context.session_snapshot.refresh(session)
        except Exception as exc:
            self._report_auto_preparation_failure(run, exc)
            return current_state

        async def after_stale_request() -> RequestState:
            if not continue_same_run or provider_overflow:
                return current_state
            # The cursor already advanced. A failed rebuild must stop the Run,
            # or a later retry could treat the old request as fully current.
            return await self._host.rebuild_after_stale_compaction(context, target, messages)

        # The Model will see the request built before this refresh. A newer
        # cursor alone cannot prove that request covers the latest history.
        if appended is None or not can_carry_compaction_notes(appended):
            if forced:
                run.emit(COMPACTION_ABORTED_EVENT, {"reason": "stale_context"})
            return await after_stale_request()
        try:
            session_messages = list(context.session_snapshot.active_messages)
            # The next Model step of this Run must read a freshly loaded Skill before
            # Compaction digests it; a user request compacts without waiting.
            if (
                not forced
                and settings.strategy == "summary_tail"
                and has_unconsumed_skill_activation(session_messages, run_id=run.id)
            ):
                return current_state
            minimum_reclaim = 1 if provider_overflow else MIN_AUTO_COMPACTION_RECLAIM_TOKENS
            has_new_context = await self._host.run_transform(
                self._host.compaction_service.has_new_compactable_context,
                session_messages,
                settings,
                request_messages=continuation_request_messages or messages,
                server_files=current_state.model_shell_name is None,
                active_adapter=target.adapter,
                active_model_id=target.model_id,
                minimum_reclaim_tokens=minimum_reclaim,
                required_head_tokens=required_head_tokens,
                estimate_factor=accounting.factor(target),
            )
            if not has_new_context:
                if forced:
                    run.emit(COMPACTION_ABORTED_EVENT, {"reason": "no_compactable_context"})
                return current_state
        except Exception as exc:
            self._report_auto_preparation_failure(run, exc)
            return current_state

        token_limit = (
            settings.trigger_tokens
            if settings.trigger == "input_tokens"
            else settings.max_input_tokens
        )
        _LOGGER.debug(
            "Compaction triggered (run=%s agent=%s session=%s trigger=%s reason=%s "
            "input_tokens=%d context_capacity=%s context_window=%s ratio_threshold=%s "
            "token_limit=%s)",
            run.id,
            run.agent_id,
            run.session_id,
            trigger,
            reason,
            input_tokens,
            capacity,
            context_window,
            settings.threshold,
            token_limit,
        )
        summary: SummaryTarget | None = None
        excluded_accounts = context.excluded_accounts() if settings.summary_model else frozenset()

        compaction_started_perf = time.perf_counter()
        compaction_track = session_track(run.agent_id, run.session_id, run.project_id)
        # Chat restarts its request-build measurement after any attempt.
        context.compaction_attempts += 1
        announced = False
        committed_checkpoint: ChatMessage | None = None
        try:
            try:
                summary = await self._host.resolve_summary_adapter(
                    target, settings, excluded_accounts=excluded_accounts
                )
            except Exception as exc:
                self._report_auto_preparation_failure(run, exc)
                return current_state
            announced = (
                run.emit(
                    COMPACTION_STARTED_EVENT,
                    {
                        "context_tokens_before": input_tokens,
                        "context_usage": effective_context_usage,
                    },
                )
                is not None
            )
            try:
                checkpoint = await self._host.compaction_service.compact(
                    session_messages,
                    session_address=session.address,
                    session_generation_id=session.generation_id,
                    run_id=run.id,
                    owner_name=(
                        run.execution_owner.extension if run.execution_owner is not None else None
                    ),
                    group_id=(
                        run.execution_owner.group_id if run.execution_owner is not None else None
                    ),
                    working_project_id=run.working_project_id,
                    prompt_cache_affinity_id=context.prompt_cache_affinity_id,
                    summary_adapter=summary.adapter,
                    summary_model_id=summary.model_id,
                    summary_model_reference=summary.model_reference,
                    on_summary_usage_limit=summary.on_usage_limit,
                    summary_credentials_current=summary.credentials_current,
                    active_model_reference=f"{target.provider_id}/{target.model_id}",
                    storage=self._host.storage,
                    settings=settings,
                    request_messages=continuation_request_messages or messages,
                    active_adapter=target.adapter,
                    active_model_id=target.model_id,
                    active_tools=tools,
                    active_thinking_effort=agent.thinking_effort,
                    active_effort=current_state.effort,
                    model_shell_name=current_state.model_shell_name,
                    server_files=current_state.model_shell_name is None,
                    minimum_reclaim_tokens=minimum_reclaim,
                    required_head_tokens=required_head_tokens,
                    estimate_factor=accounting.factor(target),
                    active_context=request_input,
                )
            except CompactionInsufficientReclaimError as exc:
                run.emit(
                    COMPACTION_ABORTED_EVENT,
                    {"reason": "insufficient_reclaim"},
                )
                _LOGGER.debug(
                    "Compaction skipped because projected reclaim was too small "
                    "(run=%s session=%s trigger=%s detail=%s)",
                    run.id,
                    run.session_id,
                    trigger,
                    exc,
                )
                return current_state
            except Exception as exc:
                run.emit(
                    COMPACTION_ABORTED_EVENT,
                    {"reason": "failed"},
                )
                cause = _expected_failure_cause(exc)
                if cause is None:
                    _LOGGER.error(
                        "Compaction failed unexpectedly; continuing without compaction "
                        "(run=%s session=%s trigger=%s)",
                        run.id,
                        run.session_id,
                        trigger,
                        exc_info=True,
                    )
                else:
                    _LOGGER.warning(
                        "Compaction failed; continuing without compaction "
                        "(run=%s session=%s trigger=%s model=%s cause=%s)",
                        run.id,
                        run.session_id,
                        trigger,
                        cast(CompactionError, exc).model,
                        cause,
                    )
                return current_state

            try:
                checkpoint = await self._host.finalize_checkpoint(
                    checkpoint,
                    session_messages,
                    session,
                )
                checkpoint = checkpoint.with_compaction_duration_ms(
                    duration_ms=round((time.perf_counter() - compaction_started_perf) * 1000)
                )
            except VBotError as error:
                run.emit(COMPACTION_ABORTED_EVENT, {"reason": "failed"})
                _LOGGER.warning(
                    "Compaction checkpoint preparation failed (run=%s session=%s cause=%s)",
                    run.id,
                    run.session_id,
                    type(error).__name__,
                )
                return current_state
            except Exception:
                run.emit(COMPACTION_ABORTED_EVENT, {"reason": "failed"})
                _LOGGER.exception(
                    "Compaction checkpoint preparation failed unexpectedly (run=%s session=%s)",
                    run.id,
                    run.session_id,
                )
                return current_state
            prompt_refresh: object | None = None
            try:
                prompt_refresh = await self._host.prepare_automatic_prompt_refresh(context)
            except CompactionPromptChangedError:
                run.emit(COMPACTION_ABORTED_EVENT, {"reason": "stale_context"})
                _LOGGER.debug(
                    "Compaction discarded because permissions kept changing (run=%s session=%s)",
                    run.id,
                    run.session_id,
                )
                return current_state
            except Exception:
                _LOGGER.warning(
                    "Prompt context refresh failed after automatic Compaction "
                    "(run=%s agent=%s session=%s)",
                    run.id,
                    run.agent_id,
                    run.session_id,
                    exc_info=True,
                )

            # The summary omits what other writers appended during its Model call.
            # Notes among them follow the Tail in the checkpoint and stay in the live
            # Context; any other entry makes the summary stale. A writer that lands
            # during the projection fails the commit, so the next attempt absorbs it
            # too, up to a bound: the next boundary starts over.
            carried_notes = 0
            for _attempt in range(AUTO_COMPACTION_COMMIT_ATTEMPTS):
                async with self._host.sessions.write_lock(session.address):
                    appended = await context.session_snapshot.refresh(session)
                if appended is None:
                    break
                carried = carry_notes_into_checkpoint(checkpoint, appended)
                if carried is None:
                    break
                checkpoint = carried
                carried_notes += len(appended)
                session_messages = list(context.session_snapshot.active_messages)
                try:
                    (
                        projected,
                        rebuilt_state,
                    ) = await self._host.project_automatic_compaction_request(
                        context=context,
                        target=target,
                        session_messages=session_messages,
                        checkpoint=checkpoint,
                        context_tokens_before=input_tokens,
                        prompt_refresh=prompt_refresh,
                        live_request_messages=messages if continue_same_run else None,
                    )
                except Exception:
                    self._abort_failed_projection(run)
                    return current_state
                run.raise_if_cancelled()
                if await self._host.commit_automatic_checkpoint(
                    context,
                    projected,
                    prompt_refresh=prompt_refresh,
                    request_state=rebuilt_state,
                ):
                    committed_checkpoint = projected
                    break
                # The commit waits through Stop to learn whether it stored a
                # checkpoint. A refused write grants no permission to try again.
                run.raise_if_cancelled()
            if committed_checkpoint is None:
                run.emit(COMPACTION_ABORTED_EVENT, {"reason": "stale_context"})
                announced = False
                _LOGGER.debug(
                    "Compaction discarded because the Session changed during its Model call "
                    "(run=%s session=%s trigger=%s)",
                    run.id,
                    run.session_id,
                    trigger,
                )
                return await after_stale_request()
            accounting.reset()
            self._emit_compaction_completed(
                run, context.session_snapshot.active_messages, committed_checkpoint
            )
            _log_compaction_completed(
                run,
                committed_checkpoint,
                trigger=trigger,
                reason=reason,
                input_tokens=input_tokens,
                carried_notes=carried_notes,
            )
            return rebuilt_state
        except asyncio.CancelledError:
            if announced and committed_checkpoint is None:
                self._emit_compaction_cancelled(run)
            raise
        except Exception:
            if announced and committed_checkpoint is None:
                run.emit(COMPACTION_ABORTED_EVENT, {"reason": "failed"}, allow_after_cancel=True)
            raise
        finally:
            try:
                if summary is not None and summary.adapter is not target.adapter:
                    await self._host.close_adapter(summary.adapter)
            finally:
                record_span(
                    "chat.compaction",
                    compaction_started_perf,
                    track=compaction_track,
                    name="compaction",
                    args={"run_id": run.id, "trigger": "auto"},
                )

    async def _soft_compact(
        self,
        context: Any,
        target: Any,
        current_state: RequestState,
        request_messages: list[JsonObject] | None,
        allow_soft: bool,
    ) -> RequestState:
        """Soft-compact at the Run's first request; any failure keeps the request."""
        if not allow_soft or context.run.iteration_count != 0:
            return current_state
        try:
            soft_state = await self._host.soft_compact(
                context, target, request_messages or current_state.messages
            )
        except Exception:
            _LOGGER.warning(
                "Soft compaction failed; continuing without it (run=%s session=%s)",
                context.run.id,
                context.run.session_id,
                exc_info=True,
            )
            return current_state
        return soft_state if soft_state is not None else current_state

    @staticmethod
    def _report_auto_preparation_failure(run: Run, error: Exception) -> None:
        if run.compaction_state == "pending":
            run.emit(COMPACTION_ABORTED_EVENT, {"reason": "failed"})
        if isinstance(error, VBotError):
            _LOGGER.warning(
                "Compaction preparation failed (run=%s session=%s cause=%s)",
                run.id,
                run.session_id,
                type(error).__name__,
            )
        else:
            _LOGGER.error(
                "Compaction preparation failed unexpectedly (run=%s session=%s)",
                run.id,
                run.session_id,
                exc_info=error,
            )

    @staticmethod
    def _emit_compaction_cancelled(run: Run) -> None:
        # Settle the already published start without introducing any late output.
        run.emit(COMPACTION_ABORTED_EVENT, {"reason": "cancelled"}, allow_after_cancel=True)

    @staticmethod
    def _abort_failed_projection(run: Run) -> None:
        run.emit(COMPACTION_ABORTED_EVENT, {"reason": "failed"})
        _LOGGER.warning(
            "Post-compaction request projection failed; continuing without Compaction",
            exc_info=True,
        )

    @staticmethod
    def _emit_compaction_completed(
        run: Run,
        session_messages: list[ChatMessage],
        checkpoint: ChatMessage,
    ) -> None:
        """Publish the one completed-checkpoint payload used by every trigger."""
        checkpoint_usage = checkpoint.usage or {}
        context_usage = checkpoint_context_usage(
            checkpoint, latest_context_window(session_messages)
        )
        if context_usage is not None:
            run.terminal_payload_extras["context_usage"] = context_usage
        payload: JsonObject = {
            "message": checkpoint.to_dict(),
            "checkpoint": checkpoint_ordinal(session_messages, checkpoint.id),
            "checkpoint_id": checkpoint.id,
            "context_tokens_before": checkpoint_usage.get("context_tokens_before"),
            "context_tokens_after": checkpoint_usage.get("context_tokens_after"),
        }
        if context_usage is not None:
            payload["context_usage"] = context_usage
        payload["duration_ms"] = checkpoint_usage["compaction_duration_ms"]
        # The checkpoint is already stored: a Stop that arrived during its commit
        # must not hide it.
        run.emit(COMPACTION_COMPLETED_EVENT, payload, allow_after_cancel=True)

    async def _run_compaction_settings(self, context: Any) -> CompactionSettings:
        """The Run's settings for this decision; resolved again only after a change.

        A decision must see a Policy change made since the previous one. The
        Agent level is fixed for the Run; the Session and global levels change
        only through metadata writes and Settings saves or reloads of this
        process, whose revisions are read before resolving.
        """
        run, agent = context.run, context.agent
        revisions = (self._host.sessions.metadata_revision, self._host.storage.settings_revision)
        cached = context.compaction_settings
        if cached is not None and cached[0] is agent and cached[1] == revisions:
            return cast(CompactionSettings, cached[2])
        settings = await self._host.run_transform(
            self._load_compaction_settings,
            agent,
            agent_id=run.agent_id,
            session_id=run.session_id,
            project_id=run.project_id,
        )
        context.compaction_settings = (agent, revisions, settings)
        return cast(CompactionSettings, settings)

    def _load_compaction_settings(
        self,
        agent: Any,
        *,
        agent_id: str,
        session_id: str,
        project_id: str | None,
    ) -> CompactionSettings:
        """Resolve Session override → Agent default → global Compaction Policy."""
        session_policy = self._host.sessions.metadata_value(
            SessionAddress(project_id=project_id, agent_id=agent_id, session_id=session_id),
            COMPACTION_POLICY_META_KEY,
        )
        raw_settings = effective_compaction_policy(
            session_policy,
            getattr(agent, "compaction_policy", None),
            self._host.storage.load_compaction_settings,
        )
        trigger = raw_settings["trigger"]
        strategy = raw_settings["strategy"]
        trigger_type = str(trigger["type"])
        return CompactionSettings(
            auto=bool(raw_settings["enabled"]),
            trigger=trigger_type,
            threshold=float(trigger.get("threshold", 0.8)),
            trigger_tokens=int(trigger.get("tokens", 100_000)),
            max_input_tokens=(
                int(trigger["tokens"])
                if trigger_type == "context_ratio" and "tokens" in trigger
                else None
            ),
            strategy=str(strategy["type"]),
            tail_tokens=int(strategy.get("tail_tokens", 15_000)),
            summary_model=strategy.get("summary_model"),
        )


def _log_compaction_completed(
    run: Run,
    checkpoint: ChatMessage,
    *,
    trigger: str,
    reason: str,
    input_tokens: int,
    carried_notes: int | None = None,
) -> None:
    """Write the one INFO line of a committed Compaction.

    ``trigger`` is ``auto`` for a configured threshold and ``manual`` for a
    user request; ``reason`` names the threshold or the request path.
    """
    usage = checkpoint.usage or {}
    notes = "" if carried_notes is None else f" carried_notes={carried_notes}"
    _LOGGER.info(
        "Compaction completed (run=%s agent=%s session=%s trigger=%s reason=%s "
        "input_tokens=%d tokens_after=%s%s duration_ms=%s)",
        run.id,
        run.agent_id,
        run.session_id,
        trigger,
        reason,
        input_tokens,
        usage.get("context_tokens_after"),
        notes,
        usage.get("compaction_duration_ms"),
    )


def _expected_failure_cause(error: Exception) -> str | None:
    """Describe an expected Compaction failure; ``None`` marks an unexpected one.

    A failure is expected when Compaction raised it itself, for example for a
    rejected summary, or wrapped a vBot error such as a Provider or network
    failure. Any other exception is a defect whose traceback belongs in the log.
    """
    if not isinstance(error, CompactionError):
        return None
    cause = error.__cause__
    if cause is None:
        return str(error)
    if isinstance(cause, VBotError):
        return f"{type(cause).__name__}: {cause}"
    return None
