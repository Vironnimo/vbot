"""Terminal Chat history, Run completion observers and Adapter cleanup."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from core.chat._plan_followup import settle_plan
from core.chat._workers import _CHAT_TRANSFORM_WORKERS
from core.chat.events import _persist_run_error
from core.chat.usage import latest_session_context_usage
from core.extensions import HookContext
from core.runs import Run, RunInterruptedError, RunKind, RunStatus
from core.sessions import ChatSession, ChatSessionManager
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.chat._run_state import (
        ChatLoopDependencies,
        ReflectionNotifier,
        _RunExecutionContext,
    )

_LOGGER = get_logger("chat")


def completion_outcome(status: RunStatus) -> Literal["success", "cancelled", "error"]:
    if status == RunStatus.COMPLETED:
        return "success"
    if status == RunStatus.CANCELLED:
        return "cancelled"
    return "error"


async def finish_run(dependencies: ChatLoopDependencies, context: _RunExecutionContext) -> None:
    run, session = context.run, context.session
    try:
        # Detach and compute final statistics once, off the Event Loop. Run
        # cancellation must not skip worker admission or lose the result:
        # reverted edits still need their explicit zero terminal totals.
        try:
            change_stats = await _CHAT_TRANSFORM_WORKERS.run(
                dependencies.change_tracker.take_run_stats, (session.address, run.id)
            )
            if change_stats is not None:
                run.terminal_payload_extras["change_stats"] = change_stats
        except Exception:
            _LOGGER.warning("Failed to compute change statistics for run %s", run.id, exc_info=True)
        # The Run's completion deletes the stored draft; no write may follow it.
        await context.stream_draft.settle()
        # Session usage totals ride every terminal event so accessors can
        # keep their session-level token/cache display current without
        # re-fetching history. Diagnostics only — never mask the outcome.
        try:
            await context.session_snapshot.refresh(session)
            terminal_context_usage = await _CHAT_TRANSFORM_WORKERS.run(
                latest_session_context_usage,
                context.session_snapshot.active_messages.copy(),
            )
            run.terminal_payload_extras["session_usage"] = context.session_snapshot.session_usage
            # A first request can fail before it leaves a durable Context anchor.
            # Clear its in-flight projection for reconnect and terminal events.
            if terminal_context_usage is not None or "context_usage" in run.terminal_payload_extras:
                run.terminal_payload_extras["context_usage"] = terminal_context_usage
        except Exception:
            _LOGGER.warning("Failed to aggregate Session Usage for run %s", run.id, exc_info=True)

    finally:
        await context.close_primary_adapter()


def register_run_end(
    dependencies: ChatLoopDependencies,
    reflection_service: ReflectionNotifier | None,
    context: _RunExecutionContext,
) -> None:
    """Register both lifecycle notifications before asynchronous cleanup can suspend."""
    run, request, session = context.run, context.request, context.session
    plans = dependencies.plans
    if plans is not None:

        async def settle(status: RunStatus) -> None:
            try:
                await settle_plan(
                    plans,
                    session.address,
                    run_id=run.id,
                    status=status,
                    continues_work=run.run_kind == RunKind.SYSTEM,
                    work_pending=lambda: dependencies.background_work_pending(session.address),
                )
            except Exception:
                _LOGGER.warning("Failed to settle the plan of run %s", run.id, exc_info=True)

        run.add_completion_finalizer(settle)
    extension_registry = dependencies.get_extension_registry()
    if extension_registry is not None:

        async def notify_extensions(status: RunStatus) -> None:
            session.begin_defer_notes()
            extension_ctx = HookContext(
                session_id=run.session_id,
                agent_id=run.agent_id,
                run_id=run.id,
                add_note=session.add_note,
            )
            try:
                await extension_registry.dispatch_run_end(
                    extension_ctx,
                    session_id=run.session_id,
                    agent_id=run.agent_id,
                    outcome=completion_outcome(status),
                )
            finally:
                async with dependencies.sessions.write_lock(session.address):
                    await context.session_snapshot.flush_deferred_notes(session)

        run.add_completion_finalizer(notify_extensions)

    # A review forks only after the manager commits this Run. Forking
    # during executor cleanup would exclude the still-running turn,
    # including any Compaction checkpoints it just created.
    if (
        reflection_service is not None
        and request.temporary_binding is None
        and request.temporary_parent_binding is None
        and run.execution_owner is None
    ):

        async def notify_reflection(status: RunStatus) -> None:
            try:
                reflection_service.notify_run_end(
                    run,
                    context.agent,
                    internal=request.internal,
                    outcome=completion_outcome(status),
                )
            except Exception:
                _LOGGER.warning(
                    "Reflection run-end notification failed (run=%s)", run.id, exc_info=True
                )

        run.add_completion_observer(notify_reflection)


async def persist_terminal_error(
    run: Run, session: ChatSession, exc: BaseException, *, sessions: ChatSessionManager
) -> None:
    """Persist failures from preparation or execution before the Run settles."""
    if (
        isinstance(exc, Exception)
        and not isinstance(exc, RunInterruptedError)
        and not run.cancel_requested
    ):
        try:
            await _persist_run_error(run, session, exc, sessions=sessions)
        except Exception:
            _LOGGER.warning("Failed to persist error for run %s", run.id, exc_info=True)
