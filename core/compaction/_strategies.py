"""Plan Compaction input, retained history and token accounting without Model I/O."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from core.chat import project_compaction_messages, system_reminder_request_message
from core.chat.messages import ChatMessage, JsonObject, compaction_user_quote_text
from core.chat.wire_shaping import notes_missing_from_request
from core.compaction._estimates import _history_tokens
from core.compaction._tail import (
    _is_compaction_checkpoint_note,
    _is_compaction_user_quote,
    _plan_working_tail,
)
from core.compaction._tail_types import RequestTokenEstimator
from core.compaction.errors import CompactionError
from core.providers.effort_updates import is_effort_update

TRIGGER_CONTEXT_RATIO = "context_ratio"
TRIGGER_INPUT_TOKENS = "input_tokens"
STRATEGY_SUMMARY_TAIL = "summary_tail"
STRATEGY_CONTINUATION = "continuation"
_USER_INSTRUCTION_INTRO = (
    "The user gave the following focus for this compaction. Follow it when deciding what to "
    "emphasize or condense without dropping the details the requirements above name:"
)
COMPACTION_TRIGGER_AUTO = "auto"
COMPACTION_TRIGGER_MANUAL = "manual"
COMPACTION_TRIGGERS = frozenset({COMPACTION_TRIGGER_AUTO, COMPACTION_TRIGGER_MANUAL})

ModelTarget = Literal["active", "summary"]


@dataclass(frozen=True)
class CompactionSettings:
    """Resolved Compaction Policy for one evaluation."""

    auto: bool = True
    threshold: float = 0.8
    tail_tokens: int = 15_000
    summary_model: str | None = None
    trigger: str = TRIGGER_CONTEXT_RATIO
    trigger_tokens: int = 100_000
    max_input_tokens: int | None = None
    strategy: str = STRATEGY_SUMMARY_TAIL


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
    required_head_tokens: int = 0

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

    def compacted_token_count(
        self, head: list[ChatMessage], uncovered: tuple[ChatMessage, ...]
    ) -> int:
        """Add only the part of the summarized Head that actually leaves Context."""
        summarized = self.history_tokens(_summarized_messages(head, uncovered))
        restored = self.history_tokens(_restored_head_batch(self.messages, len(head)))
        return self.previous_compacted_token_count + max(0, summarized - restored)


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
            required_head_tokens=context.required_head_tokens,
        )
        head = messages[: tail_plan.boundary_index]
        request_prefix = _request_prefix_before_tail(
            context.request_messages,
            tail_plan.request_start,
        )
        # Keep the active request's effort transitions without its Tail content.
        # The Adapter folds adjacent updates while preserving the original base
        # effort. route_effort removes them for other targets and unsupported routes.
        tail_updates = (
            message
            for message in context.request_messages[len(request_prefix) :]
            if is_effort_update(message)
        )
        uncovered = _notes_outside_request(head, request_prefix, server_files=context.server_files)
        prompt = _build_compaction_instruction(
            context.storage.read_prompt_fragment("compaction.md"),
            context.instruction,
        )
        if not prompt:
            raise CompactionError("Compaction System Reminder must render as one request message")
        return CompactionPlan(
            model_messages=(
                *request_prefix,
                *tail_updates,
                system_reminder_request_message(prompt),
            ),
            model_target="summary",
            after_summary=(*uncovered, *tail_plan.retained_messages),
            user_quote=_summary_user_quote(head, tail_plan.retained_messages),
            compacted_token_count=context.compacted_token_count(head, uncovered),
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
        reminder = _build_compaction_instruction(base_instruction, context.instruction)
        model_messages = (
            *context.request_messages,
            system_reminder_request_message(reminder),
        )
        messages = list(context.messages)
        uncovered = _notes_outside_request(
            messages, context.request_messages, server_files=context.server_files
        )
        return CompactionPlan(
            model_messages=model_messages,
            model_target="active",
            after_summary=uncovered,
            compacted_token_count=context.compacted_token_count(messages, uncovered),
        )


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


def _restored_head_batch(messages: Sequence[ChatMessage], head_size: int) -> list[ChatMessage]:
    """Return the pending Tool batch that replay adds back from the Head.

    Even a non-empty Tail can start after the last Tool Result, for example
    at a new User message. A whole-step Tail never splits that batch.
    """
    tail = list(messages[head_size:])
    return project_compaction_messages(messages, tail)[len(tail) :]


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


def _request_prefix_before_tail(
    request_messages: tuple[JsonObject, ...],
    request_start: int | None,
) -> tuple[JsonObject, ...]:
    """Slice the already-built provider request immediately before the Tail."""

    if not request_messages or request_start is None:
        raise CompactionError("Summary+Tail compaction requires an active request Context")
    return tuple(dict(item) for item in request_messages[:request_start])


def _build_compaction_instruction(
    prompt_fragment: str,
    instruction: str | None = None,
) -> str:
    sections = [prompt_fragment.strip()]
    if instruction and instruction.strip():
        sections.append(
            f"{_USER_INSTRUCTION_INTRO}\n<user_instruction>\n{instruction.strip()}\n</user_instruction>"
        )
    return "\n\n".join(sections)
