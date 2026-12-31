"""Select available Model routes, activate fallbacks and release candidate Adapters."""

from __future__ import annotations

from contextlib import AsyncExitStack
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from core.chat._request_targets import _ChainRoute
from core.chat._run_state import RequestBuildInputs
from core.chat.errors import ChatError
from core.chat.events import _close_adapter, _persist_run_error
from core.chat.messages import ChatMessage, ModelFallback
from core.chat.model_resolution import parse_bare_model
from core.chat.recovery import RoutePatience
from core.chat.streaming import model_fallback_scope
from core.providers.errors import ProviderUsageLimitError
from core.runs import MODEL_FALLBACK_ACTIVATED_EVENT, RunInterruptedError
from core.utils.errors import ConfigError, ProviderError, VBotError
from core.utils.logging import get_logger
from core.utils.timestamps import format_canonical_timestamp
from core.utils.workers import settle_before_cancelling

if TYPE_CHECKING:
    from core.chat._agentic_progression import AgenticProgression
    from core.chat._request_builder import RequestBuilder
    from core.chat._run_state import (
        _ModelTarget,
        _RunExecutionContext,
    )
    from core.sessions import ChatSessionManager

_LOGGER = get_logger("chat")


async def serve_with_fallback(
    context: _RunExecutionContext,
    requests: RequestBuilder,
    progression: AgenticProgression,
    recovery_note: str,
    *,
    sessions: ChatSessionManager,
) -> ChatMessage:
    """Serve the Run on the primary route, then on the Model fallback chain.

    A route gives up once its recovery budget is spent; the next route then
    serves the rest of the Run. Routes that recently gave up in any Run of
    this Chat Loop (:class:`RouteHealth`) go last, so a new Run starts on
    the first route expected to answer. A failure scoped to an account
    skips later routes on the same Connection and account; a failure no
    other route can fix ends the Run. When no route completes, the last
    failure determines the outcome. Candidate construction failures only
    log a warning and skip that candidate: one broken binding must never
    take down the whole escape route.
    """
    run, session = context.run, context.session
    agent = context.agent
    primary = context.primary_target
    health = requests.targets.health
    primary_route = _ChainRoute(
        binding=primary.public_model,
        provider_id=primary.provider_id,
        connection_id=primary.connection_id,
        model_id=primary.model_id,
        reference=primary.model_reference,
    )
    credential_revisions = health.credential_revisions()
    chain = context.fallback_routes
    served: set[str] = set()
    excluded_scopes: set[str] = set()
    context.excluded_accounts = lambda: health.exhausted_accounts() | excluded_scopes
    acquired: dict[str, _ModelTarget] = {}

    def remaining() -> list[_ChainRoute]:
        candidates = [
            route
            for route in (primary_route, *chain)
            if route.reference not in served and route.connection_scope not in excluded_scopes
        ]
        return sorted(candidates, key=lambda route: health.retry_at(route.reference) is not None)

    async def close_candidate(reference: str) -> None:
        # Cancellation callbacks and normal cleanup share ownership, so a
        # prefetched Adapter closes once even when both paths reach it.
        candidate = acquired.pop(reference, None)
        if candidate is not None:
            await settle_before_cancelling(_close_adapter(candidate.adapter))

    known_reset: float | None = None

    async def next_target() -> tuple[_ChainRoute, _ModelTarget] | None:
        nonlocal known_reset
        # Look ahead only as far as the next constructable route. An unusable
        # escape route must not shorten the route that can actually serve.
        for candidate in remaining():
            if (reset := health.account_reset(candidate.connection_scope)) is not None:
                known_reset = min(known_reset, reset) if known_reset is not None else reset
                continue
            if candidate is primary_route:
                return candidate, primary
            if candidate.reference in acquired:
                return candidate, acquired[candidate.reference]
            target = await requests.targets.acquire_fallback(candidate, agent)
            if target is None:
                served.add(candidate.reference)
                continue
            acquired[candidate.reference] = target
            adapters.push_async_callback(close_candidate, candidate.reference)

            def close_on_cancel(reference: str = candidate.reference) -> Any:
                return close_candidate(reference)

            run.add_cancel_callback(close_on_cancel)
            return candidate, target
        return None

    previous_inputs = context.configured_model_inputs
    previous: _ChainRoute | None = None
    first_failure: ProviderError | RunInterruptedError | None = None
    last_failure: ProviderError | RunInterruptedError | None = None
    async with AsyncExitStack() as adapters:
        while selected := await next_target():
            route, target = selected
            served.add(route.reference)
            try:
                fallback_follows = await next_target() is not None
                context.recovery.serve(
                    route.reference,
                    RoutePatience.for_route(
                        fallback_follows=fallback_follows,
                        failed_recently=health.failed_recently(route.reference),
                    ),
                )
                if previous is not None or route.binding != agent.model:
                    await _switch_route(
                        context,
                        requests,
                        recovery_note,
                        sessions=sessions,
                        from_route=previous
                        or (primary_route if primary.public_model == agent.model else None),
                        to_route=route,
                        previous_inputs=previous_inputs,
                        target=target,
                        failure=last_failure,
                    )
                previous = route
                previous_inputs = target.direct_inputs
                if (reset := health.account_reset(route.connection_scope)) is not None:
                    known_reset = min(known_reset, reset) if known_reset is not None else reset
                    continue
                try:
                    completed = await progression._send_until_final(context, target)
                except (ProviderError, RunInterruptedError) as failure:
                    if context.recovery.completed(route.reference):
                        health.recovered(route.reference)
                    first_failure = first_failure or failure
                    last_failure = failure
                    scope = model_fallback_scope(failure)
                    if scope is None:
                        break
                    if scope == "connection":
                        excluded_scopes.add(route.connection_scope)
                        if (
                            isinstance(failure, ProviderUsageLimitError)
                            and failure.resets_at is not None
                        ):
                            health.account_exhausted(
                                route.connection_scope,
                                failure.resets_at,
                                credential_revisions=credential_revisions,
                            )
                    elif fallback_follows and (
                        isinstance(failure, RunInterruptedError) or failure.retryable
                    ):
                        health.failed(route.reference)
                    continue
                except (ChatError, ConfigError, VBotError) as failure:
                    await _persist_run_error(run, session, failure, sessions=sessions)
                    raise
                health.recovered(route.reference)
                return completed
            finally:
                if target is not primary:
                    await close_candidate(route.reference)
    if last_failure is None and known_reset is not None:
        reset_time = datetime.fromtimestamp(known_reset, UTC)
        cached_limit = ProviderUsageLimitError(
            "Subscription usage limit reached; it resets at "
            f"{reset_time.astimezone(primary.adapter.display_timezone):%Y-%m-%d %H:%M %Z}.",
            resets_at=reset_time,
        )
        await _persist_run_error(run, session, cached_limit, sessions=sessions)
        raise cached_limit
    assert first_failure is not None and last_failure is not None
    if not isinstance(last_failure, RunInterruptedError):
        await _persist_run_error(run, session, last_failure, sessions=sessions)
    if last_failure is first_failure:
        raise last_failure
    raise last_failure from first_failure


async def _switch_route(
    context: _RunExecutionContext,
    requests: RequestBuilder,
    recovery_note: str,
    *,
    sessions: ChatSessionManager,
    from_route: _ChainRoute | None,
    to_route: _ChainRoute,
    previous_inputs: str,
    target: _ModelTarget,
    failure: ProviderError | RunInterruptedError | None,
) -> None:
    """Record the switch to ``to_route`` and rebuild the request for ``target``."""
    run, session = context.run, context.session
    from_model = from_route.binding if from_route else context.agent.model
    retry_at = None
    if from_route is not None:
        health = requests.targets.health
        retry_at = health.account_reset(from_route.connection_scope) or health.retry_at(
            from_route.reference
        )
    retry_at_text = (
        format_canonical_timestamp(datetime.fromtimestamp(retry_at, UTC))
        if retry_at is not None
        else None
    )
    run.model = parse_bare_model(to_route.binding)
    run.model_reference = target.model_reference
    # The next request resolves the effort for the new Model.
    run.thinking_effort = None
    if failure is None and retry_at is not None:
        _LOGGER.info(
            "Model route cooling down; Run starts on fallback (run=%s from=%s to=%s until=%s)",
            run.id,
            from_model,
            to_route.binding,
            retry_at_text,
        )
    else:
        _LOGGER.warning(
            "Model fallback activated (run=%s from=%s to=%s)",
            run.id,
            from_model,
            to_route.binding,
        )
    direct_inputs = target.direct_inputs
    suffix = direct_inputs if direct_inputs != previous_inputs else ""
    # A Provider failure can leave a fresh partial, while an exhausted
    # retry can carry an older one that already received a reminder.
    # Only the history tail identifies a partial still awaiting its note.
    needs_continuation = False
    if context.interruption_chain:
        history = context.session_snapshot.active_messages
        needs_continuation = (
            bool(history)
            and history[-1].role == "assistant"
            and history[-1].id == context.interruption_chain[-1].id
        )

    async def record_switch() -> None:
        switch = ModelFallback(from_model, to_route.binding, retry_at=retry_at_text)
        await session.add_note_async(
            f"Model {from_model} unavailable. Switched to {to_route.binding} for this run{suffix}.",
            model_fallback=switch,
        )
        run.emit(MODEL_FALLBACK_ACTIVATED_EVENT, switch.to_dict(), allow_after_cancel=True)

    # Publish in the same order as concurrent Goal changes, even if Stop
    # arrives during the append. Rebuild the request outside the lock.
    async with sessions.write_lock(session.address):
        await settle_before_cancelling(record_switch())
    if needs_continuation:
        await session.add_note_async(recovery_note)
    await context.session_snapshot.refresh(session)
    context.request_state = await requests.rebuild_live_request_state(
        context.agent,
        session,
        inputs=RequestBuildInputs.from_context(context, target).with_session_messages(
            context.session_snapshot.active_messages
        ),
        live_messages=context.request_state.messages if context.request_state else [],
        route_changed=True,
    )
