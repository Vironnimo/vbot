"""Select and describe the Parent-directed answers of one exact child Run."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from core.chat.messages import assistant_text, final_answer_text
from core.runs import (
    Run,
    RunInterruptedError,
    RunStatus,
    is_silent_answer,
)
from core.sessions import SessionAddress
from core.subagents._constants import (
    FORWARDED_ANSWER_TEMPLATE,
    FORWARDED_CONTINUE_TEXT,
    FORWARDED_FAILED_TEXT,
    FORWARDED_HISTORY_KEPT_TEXT,
    FORWARDED_NO_ANSWER_TEXT,
    FORWARDED_USAGE_LIMIT_TEXT,
    PROCESS_RESTART_REASON,
    SHUTDOWN_CANCEL_REASON,
    USER_CANCEL_REASON,
)
from core.utils.surrogates import without_lone_surrogates

if TYPE_CHECKING:
    from core.chat import ChatMessage
    from core.runtime.interfaces import RuntimeServices


async def _turn_outcome(
    runtime: RuntimeServices,
    run: Run,
    *,
    generation_id: str | None = None,
    answers_only: bool = False,
) -> tuple[str, str | None, str, tuple[str, ...]] | None:
    """Return the Run's outcome, how to continue, and every complete answer in persistence order.

    Steering can continue a Run after a complete answer. Its return value is
    only the last answer, so the Session is the source for the whole report.
    A stopped or failed Run also retains its latest partial text. Silent
    answers are left out; None when nothing is directed to the Parent.
    """
    # Recovered Runs keep their terminal status but not a live exception.
    # A missing error object must never turn a failed handoff into success.
    await run.wait_settled()
    result = run.result
    outcome = "completed"
    continuation: str | None = FORWARDED_CONTINUE_TEXT
    restarted = False
    if run.status == RunStatus.CANCELLED:
        if run.cancel_reason == USER_CANCEL_REASON:
            outcome = "was cancelled by the user"
            continuation = FORWARDED_HISTORY_KEPT_TEXT
        elif run.cancel_reason in {SHUTDOWN_CANCEL_REASON, "update"}:
            outcome = "stopped before it was complete because vBot shut down"
        else:
            outcome = "was cancelled"
    elif run.status == RunStatus.INTERRUPTED:
        if isinstance(run.error, RunInterruptedError) and run.error.cause == PROCESS_RESTART_REASON:
            restarted = True
            outcome = "stopped before it was complete because vBot restarted"
        else:
            outcome = "was interrupted"
            failure = run.error.underlying() if isinstance(run.error, RunInterruptedError) else None
            if failure is not None:
                # vBot already repeated the request until its recovery gave up.
                outcome = _with_reason(outcome, failure)
                continuation = FORWARDED_FAILED_TEXT
    elif run.status == RunStatus.FAILED:
        outcome = "failed"
        continuation = (
            FORWARDED_USAGE_LIMIT_TEXT
            if getattr(run.error, "failure_class", None) == "usage_limit"
            else FORWARDED_FAILED_TEXT
        )

    session = await runtime.chat_sessions.get_async(_run_address(run))
    expected = generation_id or run.session_generation_id
    if expected is not None and expected != session.generation_id:
        return None
    messages = await session.load_run_messages_async(run.id)
    progression = [m for m in messages if m.role in {"user", "assistant", "tool", "error"}]
    if run.status == RunStatus.FAILED:
        # A Run recovered after a restart has only its persisted error message.
        reason: object = run.error
        if reason is None:
            reason = next((m.content for m in reversed(progression) if m.role == "error"), None)
        outcome = _with_reason(outcome, reason)
    # A dedicated /compact Run returns the checkpoint itself. Merely storing
    # one must not hide an ordinary turn's returned or persisted answer.
    if not progression and getattr(result, "role", None) == "compaction_checkpoint":
        return None
    ended_silent = bool(progression) and _is_silent_answer(progression[-1])
    # A successor admitted by Auto-Resume owns the unfinished follow-up.
    # Stop or a crash during Compaction after a final answer leaves it complete.
    if answers_only or (
        (run.status == RunStatus.CANCELLED or restarted)
        and (ended_silent or (progression and _is_complete_answer(progression[-1])))
    ):
        outcome = "completed"
    if outcome == "completed":
        continuation = None
    # Each entry keeps the destination at its own commit. A later Run or a later
    # steering message cannot redirect earlier answers. The footer snapshots the
    # terminal destination even when a Run failed without Assistant output.
    final_target = next(
        (
            m.subagent_reply_target
            for m in reversed(messages)
            if m.subagent_reply_target is not None
        ),
        "parent" if run.run_kind.value in {"subagent", "system"} else "user",
    )
    answers = _parent_answers(messages)
    latest = next(
        (m for m in reversed(messages) if m.role == "assistant" and _message_text(m)), None
    )
    # Normal Runs persist their return value. Keep the returned text as a
    # fallback for executors that return an answer without persisting it.
    if (
        result is not None
        and getattr(result, "role", None) == "assistant"
        and not _answer_was_saved(result, messages)
    ):
        if _message_text(result):
            latest = replace(result, subagent_reply_target=final_target)
        elif _is_silent_answer(result):
            ended_silent = True
    if (
        latest is not None
        and latest.subagent_reply_target == "parent"
        # The saved complete answers and latest text come from the same read.
        # Public Message ids can repeat even within a single Run.
        and all(m is not latest for m in answers)
        and (_is_complete_answer(latest) or outcome != "completed")
    ):
        answers.append(latest)
    # The silent answer reports nothing: the Parent is not woken for it.
    if not answers and (
        answers_only or final_target != "parent" or (outcome == "completed" and ended_silent)
    ):
        return None
    sections = [
        FORWARDED_ANSWER_TEMPLATE.format(
            kind="Answer" if _is_complete_answer(m) else "Partial answer",
            message_id=m.id,
            content=_message_text(m),
        )
        for m in answers
    ]
    return (
        outcome,
        continuation,
        "\n\n".join(sections) or FORWARDED_NO_ANSWER_TEXT,
        tuple(m.id for m in answers),
    )


def _answer_was_saved(result: ChatMessage, messages: list[ChatMessage]) -> bool:
    # Sessions stamps the Run and recipient on a copy. Match the answer itself,
    # including user-directed entries: a later target switch cannot redirect one.
    content = without_lone_surrogates(result.content)
    return any(
        m.id == result.id
        and m.role == "assistant"
        and m.content == content
        and m.phase == result.phase
        and m.interrupted == result.interrupted
        and bool(m.tool_calls) == bool(result.tool_calls)
        for m in reversed(messages)
    )


def _parent_answers(messages: list[ChatMessage]) -> list[ChatMessage]:
    return [m for m in messages if _is_complete_answer(m) and m.subagent_reply_target == "parent"]


def _is_complete_answer(message: ChatMessage) -> bool:
    text = final_answer_text(message)
    return text is not None and not is_silent_answer(text)


def _is_silent_answer(message: ChatMessage | Any) -> bool:
    return (
        getattr(message, "role", None) == "assistant"
        and not getattr(message, "interrupted", False)
        and not getattr(message, "tool_calls", None)
        and is_silent_answer(assistant_text(message))
    )


def _message_text(message: ChatMessage | Any) -> str | None:
    """The message's text, or None when it has none or is the silent answer."""
    text = assistant_text(message)
    return None if is_silent_answer(text) else text


def _run_address(run: Run) -> SessionAddress:
    return SessionAddress(
        project_id=run.project_id, agent_id=run.agent_id, session_id=run.session_id
    )


def _with_reason(outcome: str, reason: object) -> str:
    try:
        text = _single_line(str(reason or "")).rstrip(".")
    except Exception, asyncio.CancelledError:
        # An exception with a broken formatter cannot cost the Parent its answers.
        return outcome
    return f"{outcome}: {text}" if text else outcome


def _single_line(value: str) -> str:
    return " ".join(value.split())
