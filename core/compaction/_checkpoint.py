"""Build, validate and extend canonical checkpoints from Compaction plans."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from core.chat import compaction_projection_without_active_skills, project_compaction_messages
from core.chat.messages import (
    COMPACTION_SKILL_NOTE_PREFIX,
    COMPACTION_SUMMARY_END_MARKER,
    COMPACTION_SUMMARY_NOTE_PREFIX,
    TOOL_RESULT_COMPACTED_FIELD,
    ChatMessage,
)
from core.chat.wire_shaping import SYSTEM_REMINDER_CLOSE_TAG, SYSTEM_REMINDER_OPEN_TAG
from core.compaction._overflow import OVERFLOW_SUMMARY_NOTICE
from core.compaction._strategies import (
    STRATEGY_CONTINUATION,
    STRATEGY_SUMMARY_TAIL,
    _PreparedCompaction,
)
from core.compaction._tail import _is_compaction_summary_note
from core.compaction.errors import CompactionError, CompactionInsufficientReclaimError
from core.sessions import (
    is_effort_change_note,
    is_prompt_block_change_note,
    is_skill_context_note,
    is_tool_change_note,
)

COMPACTION_REFERENCE_PREFIX = (
    "Context checkpoint: the summary below records the conversation and task state up to a "
    "cutoff. The messages after this checkpoint follow the cutoff in their original order "
    "and can advance or correct that state. Continue unfinished work from the latest state "
    "across the summary and those messages, following the user's later messages. Do not "
    "restart the task or repeat completed actions only because the summary or the quoted "
    "user message mentions them:"
)
COMPACTION_CONTINUATION_REFERENCE_PREFIX = (
    "Context checkpoint: the summary below replaces the conversation up to this point. "
    "Later messages override earlier state. Continue unfinished work from the latest state "
    "without restarting the task or repeating completed actions:"
)
# Checkpoints persisted before the wording change still carry this lead; strip it too.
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
SKILL_COMPACTION_GUIDANCE = (
    "Skills active before this Compaction: {skill_names_json}. Their instructions and "
    "environment access are no longer active after this checkpoint. If a Skill is still "
    "relevant, load it again by name with the `skill` Tool before following it."
)


def build_checkpoint(
    prepared: _PreparedCompaction,
    *,
    summary: str,
    minimum_reclaim_tokens: int,
) -> ChatMessage:
    """Frame the accepted summary, validate the Projection and enforce the reclaim floor."""
    plan = prepared.plan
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


def can_carry_compaction_notes(appended: Sequence[ChatMessage]) -> bool:
    """Only plain notes can join a checkpoint after the request was built."""
    return all(
        message.role == "note"
        and not _is_epoch_bound_note(message)
        and not is_skill_context_note(message)
        for message in appended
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
    if not can_carry_compaction_notes(appended):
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


def _validate_projection(messages: list[ChatMessage]) -> None:
    pending: Counter[str] = Counter()
    for message in messages:
        if message.role in {"note", "run_summary", "agent_takeover", "error"}:
            continue
        if message.role == "assistant":
            if pending:
                raise CompactionError("Compaction projection splits an unresolved Tool cycle")
            pending.update(call.id for call in message.tool_calls or [])
            continue
        if message.role == "tool":
            call_id = message.tool_call_id
            if call_id is None or call_id not in pending:
                raise CompactionError("Compaction projection contains an orphan Tool result")
            pending[call_id] -= 1
            if not pending[call_id]:
                del pending[call_id]
            continue
        if pending:
            raise CompactionError("Compaction projection splits an unresolved Tool cycle")
    if pending:
        raise CompactionError("Compaction projection ends inside a Tool cycle")


_REFERENCE_PREFIXES = (
    COMPACTION_REFERENCE_PREFIX,
    COMPACTION_CONTINUATION_REFERENCE_PREFIX,
    _LEGACY_COMPACTION_REFERENCE_PREFIX,
)
_SUMMARY_FRAMING_LINES = (
    "",
    SYSTEM_REMINDER_OPEN_TAG,
    SYSTEM_REMINDER_CLOSE_TAG,
    *_REFERENCE_PREFIXES,
    COMPACTION_SUMMARY_END_MARKER,
)


def compaction_summary_text(content: str) -> str:
    """Unwrap one stored checkpoint for display, preserving unframed text verbatim."""
    prefix, _, body = content.partition("\n")
    end = f"\n{COMPACTION_SUMMARY_END_MARKER}"
    if prefix not in _REFERENCE_PREFIXES or not body.endswith(end):
        return content
    return body.removesuffix(end).removeprefix(f"{OVERFLOW_SUMMARY_NOTICE}\n\n")


def _summary_body(summary: str) -> str:
    """Return the Model's summary without framing or delimiters it copied from its request."""

    body = _strip_outer_summary_framing(summary)
    # A copied checkpoint prefix or marker can also share a line with text.
    for prefix in _REFERENCE_PREFIXES:
        if body.startswith(prefix):
            body = body.removeprefix(prefix).lstrip()
    return _strip_outer_summary_framing(body.removesuffix(COMPACTION_SUMMARY_END_MARKER))


def _strip_outer_summary_framing(summary: str) -> str:
    # A Model can repeat or nest complete frames without writing any summary.
    # Keep examples in the body, stripping only the outer standalone lines.
    lines = summary.splitlines()
    first, end = 0, len(lines)
    while first < end and lines[first].strip() in _SUMMARY_FRAMING_LINES:
        first += 1
    while first < end and lines[end - 1].strip() in _SUMMARY_FRAMING_LINES:
        end -= 1
    return "\n".join(lines[first:end]).strip()


def _reference_summary(body: str, *, prefix: str = COMPACTION_REFERENCE_PREFIX) -> str:
    """Frame the cutoff and continuation semantics of one historical summary."""

    return f"{prefix}\n{body}\n{COMPACTION_SUMMARY_END_MARKER}"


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
