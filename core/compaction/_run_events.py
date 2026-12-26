"""Publish the shared Compaction lifecycle and distinguish expected failure from defects."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from core.chat import checkpoint_ordinal
from core.chat.messages import JsonObject
from core.chat.usage import checkpoint_context_usage, latest_context_window
from core.compaction.errors import CompactionError
from core.runs import COMPACTION_ABORTED_EVENT, COMPACTION_COMPLETED_EVENT, COMPACTION_STARTED_EVENT
from core.utils.errors import VBotError
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.chat.messages import ChatMessage
    from core.runs import Run


_LOGGER = get_logger("compaction.coordination")


def emit_compaction_started(
    run: Run, context_usage: JsonObject | None, *, input_tokens: int | None = None
) -> bool:
    """Manual Runs can announce their start before the active request has been measured."""
    payload: JsonObject = {}
    if input_tokens is not None:
        payload["context_tokens_before"] = input_tokens
    if context_usage is not None:
        payload["context_usage"] = context_usage
    return run.emit(COMPACTION_STARTED_EVENT, payload) is not None


def report_auto_preparation_failure(run: Run, error: Exception) -> None:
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


def emit_compaction_cancelled(run: Run) -> None:
    # Settle the already published start without introducing any late output.
    run.emit(COMPACTION_ABORTED_EVENT, {"reason": "cancelled"}, allow_after_cancel=True)


def abort_failed_projection(run: Run) -> None:
    run.emit(COMPACTION_ABORTED_EVENT, {"reason": "failed"})
    _LOGGER.warning(
        "Post-compaction request projection failed; continuing without Compaction",
        exc_info=True,
    )


def emit_compaction_completed(
    run: Run,
    session_messages: list[ChatMessage],
    checkpoint: ChatMessage,
    *,
    trigger: str,
    reason: str,
    input_tokens: int,
    carried_notes: int | None = None,
) -> None:
    """Publish the one completed-checkpoint payload used by every trigger."""
    checkpoint_usage = checkpoint.usage or {}
    context_usage = checkpoint_context_usage(checkpoint, latest_context_window(session_messages))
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
        checkpoint_usage.get("context_tokens_after"),
        notes,
        checkpoint_usage.get("compaction_duration_ms"),
    )


def report_model_failure(run: Run, exc: Exception, trigger: str) -> None:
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
