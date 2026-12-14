"""Completed and interrupted Model and Tool outcome handling."""

from __future__ import annotations

import json
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from core.chat._boundaries import _finish_visible_boundary
from core.chat._output_speed import OutputTimer, complete_output_speed
from core.chat.messages import (
    CONTEXT_ESTIMATION_FIELD,
    ChatMessage,
    JsonObject,
    ToolCall,
    ToolCallRejection,
)
from core.chat.output_files import (
    AssistantFileReference,
    OutputFileScope,
    resolve_assistant_file_references,
)
from core.chat.usage import ContextTarget, RequestContextEstimate, RequestContextUsage
from core.chat.wire_shaping import (
    _assistant_continuation_dict,
    _complete_usage_with_estimates,
    quote_external_value,
)
from core.models.pricing import TokenPricing, price_usage
from core.providers.adapter import (
    TERMINAL_OUTCOME_OUTPUT_TRUNCATED,
    TERMINAL_OUTCOME_STOP,
    TERMINAL_OUTCOME_TOOL_CALLS,
    TERMINAL_OUTCOME_UNKNOWN,
    TerminalOutcome,
    build_tool_call_rejection,
)
from core.providers.reasoning import ReasoningReplayPolicy
from core.sessions import ToolResultFacts
from core.tools import ToolNotFoundError, called_tool_name, model_tool_name
from core.tools.arguments import invalid_unicode_arguments
from core.tools.model_names import BASH_TOOL_NAME
from core.tools.tool_loading import CALL_TOOL_NAME
from core.utils.errors import ProviderError
from core.utils.workers import OwnerWorkerPools

if TYPE_CHECKING:
    from core.runs import Run

_OUTPUT_FILE_WORKERS = OwnerWorkerPools[str](name="chat-output-files", max_workers=1)

MAX_IDENTICAL_FAILED_TOOL_CALLS = 8

TOOL_REPETITION_THRESHOLDS = (3, 5, 8)

MAX_TOOL_FINALIZATION_VIOLATIONS = 2

TOOL_ITERATION_LIMIT_FAILURE_CODE = "tool_iteration_limit"

TOOL_FINALIZATION_DISABLED_FAILURE_CODE = "tool_calls_disabled"

TOOL_ITERATION_LIMIT_FAILURE_MESSAGE = (
    "Not run: this Run reached its limit of {limit} Tool rounds and Tool calls are disabled."
)

TOOL_FINALIZATION_DISABLED_FAILURE_MESSAGE = (
    "Not run: Tool calls are disabled for the rest of this Run."
)

TOOL_FINALIZATION_NOTE = (
    "Tool calls are disabled for the rest of this Run because {reason}. Give your final "
    "answer now from what you already have, and name what is still missing or blocked."
)

# Reasons for each sentence: chat/agent-facing-text.md.
TOOL_REPETITION_NOTE = (
    "You called {tool} with the same arguments {count} times in a row. "
    "Compare the results before calling it again. If they add no new information, "
    "try a different approach or different arguments."
)
TOOL_REPETITION_ESCALATED_NOTE = (
    "You called {tool} with the same arguments {count} times in a row. "
    "Before repeating this call, identify what changed and why another attempt can help. "
    "Otherwise, choose a different approach or different arguments. "
    "Finish your answer if the user's request is already fulfilled."
)

STREAM_RECOVERY_NOTE = (
    "Your previous response broke off after part of its answer, which is above. Continue "
    "exactly where it stopped without repeating that text. None of that response's Tool "
    "Calls ran; call any Tool you still need again."
)

TOOL_CALLS_STREAM_RECOVERY_NOTE = (
    "Your previous response broke off. Its completed Tool Calls ran and their results are "
    "above; a Tool Call it was still writing did not run. Continue without repeating answer "
    "text or completed calls, and call any Tool you still need again."
)

OUTPUT_INTEGRITY_RECOVERY_NOTE = (
    "Your previous response ended before you finished answering. Continue from where it "
    "stopped without repeating text that is already visible, and finish the answer."
)

OUTPUT_INTEGRITY_REASONING_SUFFIX = (
    " Write the answer as plain text, without reasoning tags such as <think>."
)


def _prepare_completed_assistant(
    assistant_message: ChatMessage,
    request_messages: list[JsonObject],
    estimated_input_tokens: int,
    pricing: TokenPricing | None,
    timer: OutputTimer,
) -> ChatMessage:
    """Fill estimated Usage off the Event Loop."""
    completed = _complete_usage_with_estimates(
        assistant_message,
        request_messages,
        estimated_input_tokens=estimated_input_tokens,
    )
    usage = dict(completed.usage or {})
    completed = replace(completed, usage={**usage, "cost": price_usage(usage, pricing)})
    return complete_output_speed(completed, timer)


def _prepare_assistant_context(
    assistant: ChatMessage,
    request_messages: list[JsonObject],
    request_estimate: RequestContextEstimate,
    *,
    replay_policy: ReasoningReplayPolicy,
    accounting: RequestContextUsage,
    target: ContextTarget,
    tools: list[JsonObject],
    scope: str,
    context_window: int | None,
    calibrated: bool = False,
) -> tuple[ChatMessage, JsonObject, list[JsonObject], JsonObject, RequestContextEstimate]:
    """Record measured input and project the Assistant continuation off the Event Loop.

    Usage normalization and settlement precede this boundary;
    ``calibrated`` says that settlement already taught the calibration. Otherwise
    the calibration write, replay shaping and the new request count stay together.
    """
    request_message = _assistant_continuation_dict(assistant, replay_policy=replay_policy)
    # Interrupted Reasoning can disappear during replay; do not send an empty entry.
    request_delta = (
        [request_message]
        if any(
            request_message.get(field)
            for field in ("content", "tool_calls", "reasoning", "reasoning_meta")
        )
        else []
    )
    assert isinstance(assistant.usage, dict)
    accounting.observe_prepared(assistant.usage, request_estimate, calibrated=calibrated)
    continuation_estimate = (
        accounting.prepare(
            [*request_messages, *request_delta],
            target=target,
            tools=tools,
            scope=scope,
            pinned_tools=True,
        )
        if request_delta
        else request_estimate
    )
    usage = accounting.project_prepared(continuation_estimate, context_window=context_window)
    assistant = replace(
        assistant,
        usage={
            **assistant.usage,
            "context_usage": usage,
            CONTEXT_ESTIMATION_FIELD: accounting.estimation_record(target),
        },
    )
    return assistant, request_message, request_delta, usage, continuation_estimate


def _with_offered_tool_names(
    assistant_message: ChatMessage,
    offered: Collection[str],
    registry: Any,
    *,
    removed: Collection[str] = (),
    shell_name: str | None = None,
) -> ChatMessage:
    """Store each Tool Call under the offered Tool its called name clearly means.

    Models call Tools by names from other harnesses or with a namespace prefix
    (``Read``, ``functions.bash``, ``Grep``). Resolving before persistence makes
    history, dispatch and Run events agree, and the next request replays the
    call under the name the Model should use. ``offered`` holds the Tools in the
    request plus those announced to the Model; a Tool announced as removed is
    never remapped, even after it was unregistered, so its call fails as removed.
    """
    tool_calls = assistant_message.tool_calls
    if not tool_calls:
        return assistant_message
    resolved = _offered_tool_calls(
        tool_calls, offered, registry, removed=removed, shell_name=shell_name
    )
    if resolved == tool_calls:
        return assistant_message
    return replace(assistant_message, tool_calls=resolved)


def _offered_tool_calls(
    tool_calls: list[ToolCall],
    offered: Collection[str],
    registry: Any,
    *,
    removed: Collection[str] = (),
    shell_name: str | None = None,
) -> list[ToolCall]:
    """Resolve each call's name as :func:`_with_offered_tool_names` does."""
    registered = _RegisteredNames(registry, frozenset(removed))
    resolved = []
    for call in tool_calls:
        name = (
            called_tool_name(
                call.name,
                offered,
                registered=registered,
                arguments=call.arguments,
                shell_name=shell_name,
            )
            if offered
            else call.name
        )
        if name == call.name and not call.arguments_had_lone_surrogates:
            resolved.append(call)
            continue
        rejection = call.rejection
        if (
            call.arguments_had_lone_surrogates
            and rejection is None
            and name in {BASH_TOOL_NAME, "code_mode", "execute_code", CALL_TOOL_NAME}
        ):
            rejection = ToolCallRejection.from_dict(
                build_tool_call_rejection(
                    code="invalid_arguments",
                    message=invalid_unicode_arguments(model_tool_name(name, shell_name=shell_name)),
                    name=name,
                    arguments=call.arguments,
                )
            )
        resolved.append(
            replace(call, name=name, rejection=rejection, arguments_had_lone_surrogates=False)
        )
    return resolved


@dataclass(frozen=True)
class _RegisteredNames:
    """Membership view of the Tool registry for name resolution."""

    registry: Any
    known: frozenset[str] = frozenset()

    def __contains__(self, name: object) -> bool:
        if name in self.known:
            return True
        try:
            self.registry.get(name)
        except KeyError, ToolNotFoundError:
            return False
        return True


@dataclass
class _RepeatedToolCalls:
    """Advise on consecutive identical attempts, including successful and script calls."""

    _last_signature: tuple[str, str] | None = None
    _consecutive_count: int = 0

    def observe(
        self, name: str, arguments: JsonObject, *, shell_name: str | None = None
    ) -> str | None:
        signature = (
            name,
            json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        )
        if signature == self._last_signature:
            self._consecutive_count += 1
        else:
            self._last_signature = signature
            self._consecutive_count = 1
        if self._consecutive_count not in TOOL_REPETITION_THRESHOLDS:
            return None
        template = (
            TOOL_REPETITION_NOTE
            if self._consecutive_count == TOOL_REPETITION_THRESHOLDS[0]
            else TOOL_REPETITION_ESCALATED_NOTE
        )
        return template.format(
            tool=quote_external_value(model_tool_name(name, shell_name=shell_name)),
            count=self._consecutive_count,
        )

    def reset(self) -> None:
        self._last_signature = None
        self._consecutive_count = 0


@dataclass
class _FailedToolCallCircuitBreaker:
    """Stop one Run after repeated identical failed Tool Calls make no progress."""

    limit: int = MAX_IDENTICAL_FAILED_TOOL_CALLS
    _last_signature: tuple[str, str, str, str, str] | None = None
    _consecutive_count: int = 0

    def observe(
        self,
        tool_calls: Sequence[ToolCall],
        tool_messages: Sequence[ChatMessage],
        registry: Any | None = None,
    ) -> str | None:
        """Return the Tool name when the failure threshold is reached."""

        for tool_call, tool_message in zip(tool_calls, tool_messages, strict=True):
            error_code = _tool_message_failure_code(tool_message)
            if error_code is None:
                self._reset()
                continue
            fingerprint = ""
            fingerprint_resolver = getattr(registry, "schema_fingerprint", None)
            if callable(fingerprint_resolver):
                try:
                    fingerprint = str(fingerprint_resolver(tool_call.name))
                except KeyError, ToolNotFoundError, ValueError:
                    fingerprint = ""
            signature = (
                tool_call.name,
                json.dumps(
                    tool_call.arguments,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                error_code,
                fingerprint,
                tool_call.rejection.fingerprint if tool_call.rejection is not None else "",
            )
            if signature == self._last_signature:
                self._consecutive_count += 1
            else:
                self._last_signature = signature
                self._consecutive_count = 1
            if self._consecutive_count >= self.limit:
                return tool_call.name
        return None

    def _reset(self) -> None:
        self._last_signature = None
        self._consecutive_count = 0


@dataclass
class _ToolProgress:
    """Run-owned Tool budgets, preserved when the Model route changes."""

    iteration_count: int = 0
    repeated_calls: _RepeatedToolCalls = field(default_factory=_RepeatedToolCalls)
    failed_calls: _FailedToolCallCircuitBreaker = field(
        default_factory=_FailedToolCallCircuitBreaker
    )
    finalization_reason: str | None = None
    finalization_violations: int = 0


def _tool_message_failure_code(message: ChatMessage) -> str | None:
    """Return one stable Tool failure code, or ``None`` for non-failures."""

    if not isinstance(message.content, str):
        return None
    try:
        result = json.loads(message.content)
    except TypeError, ValueError:
        return None
    if not isinstance(result, dict) or result.get("ok") is not False:
        return None
    error = result.get("error")
    if not isinstance(error, dict):
        return "unknown_failure"
    code = error.get("code")
    return code if isinstance(code, str) and code else "unknown_failure"


# Failure codes that mean the Tool call was cancelled rather than failed.
_CANCELLED_TOOL_CODES = frozenset(
    {"cancelled", "tool_cancelled", "user_cancelled", "cancelled_by_user"}
)


def tool_result_facts(tool_messages: Sequence[ChatMessage]) -> dict[str, ToolResultFacts]:
    """Report how each Tool call ended, read from its Tool Result envelope.

    Sessions stores these facts with the Tool Result, so history readers never
    parse Tool output. A result that is not a failure envelope completed.
    """
    facts: dict[str, ToolResultFacts] = {}
    for message in tool_messages:
        if message.role != "tool" or message.tool_call_id is None:
            continue
        result: Any = None
        if isinstance(message.content, str):
            try:
                result = json.loads(message.content)
            except TypeError, ValueError:
                result = None
        facts[message.tool_call_id] = tool_result_fact(result)
    return facts


def tool_result_fact(result: object) -> ToolResultFacts:
    """Read an envelope directly when the caller already has its decoded data."""
    if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
        return ToolResultFacts(status="completed")
    if result["ok"]:
        return ToolResultFacts(status="completed", ok=True)
    error = result.get("error")
    error = error if isinstance(error, dict) else {}
    code = error.get("code")
    code = code if isinstance(code, str) and code else None
    retryable = error.get("retryable")
    attempts = error.get("attempts_made")
    return ToolResultFacts(
        status="cancelled" if code in _CANCELLED_TOOL_CODES else "failed",
        ok=False,
        error_code=code,
        error_retryable=retryable if isinstance(retryable, bool) else None,
        error_attempts=(
            attempts
            if isinstance(attempts, int) and not isinstance(attempts, bool) and attempts >= 0
            else None
        ),
    )


def _terminal_outcome_error(
    terminal_outcome: TerminalOutcome | None,
    *,
    has_tool_calls: bool,
) -> ProviderError | None:
    """Return a fail-closed error for an unsafe or inconsistent terminal state."""

    if terminal_outcome is None:
        return None
    if terminal_outcome == TERMINAL_OUTCOME_OUTPUT_TRUNCATED:
        return None
    if (
        terminal_outcome == TERMINAL_OUTCOME_STOP
        and not has_tool_calls
        or terminal_outcome == TERMINAL_OUTCOME_TOOL_CALLS
        and has_tool_calls
    ):
        return None
    return ProviderError(
        f"Provider ended the Assistant turn with unsafe terminal outcome {terminal_outcome!r}",
        retryable=False,
    )


def _combined_interrupted_result(messages: list[ChatMessage]) -> ChatMessage:
    """Return one consumer-facing view of every visible recovery fragment."""
    if not messages:
        raise AssertionError("interrupted result requires at least one Assistant message")
    if len(messages) == 1:
        return messages[0]

    latest = messages[-1]
    if latest.model is None:
        raise AssertionError("interrupted Assistant result requires a model")
    content = "".join(message.content for message in messages if isinstance(message.content, str))
    reasoning = "".join(message.reasoning for message in messages if message.reasoning)
    # Each stored fragment already owns its authorized links and saved bytes.
    # Combining fragments must neither read a second copy nor create a marker
    # out of text that crossed a recovery boundary.
    references = []
    row = column = 0
    ends_cr = False
    for fragment in messages:
        if not isinstance(fragment.content, str) or not fragment.content:
            continue
        if ends_cr and fragment.content.startswith("\n"):
            row -= 1
        for ref in fragment.output_files or ():
            shift = column if ref.line_index == 0 else 0
            references.append(
                replace(
                    ref,
                    line_index=ref.line_index + row,
                    start_index=ref.start_index + shift,
                    end_index=ref.end_index + shift,
                )
            )
        lines = (fragment.content + " ").splitlines()
        row += len(lines) - 1
        column = (column if len(lines) == 1 else 0) + len(lines[-1]) - 1
        ends_cr = fragment.content.endswith("\r")
    return ChatMessage.assistant(
        model=latest.model,
        content=content or None,
        output_files=references or None,
        reasoning=reasoning or None,
        reasoning_scope=latest.reasoning_scope,
        phase=latest.phase,
        usage=latest.usage,
        interrupted=True,
        interruption_cause=latest.interruption_cause,
    )


def _terminal_tool_failure(
    terminal_outcome: TerminalOutcome | None,
) -> tuple[str, str]:
    """Return the canonical Tool failure used when dispatch is forbidden."""

    if terminal_outcome == TERMINAL_OUTCOME_OUTPUT_TRUNCATED:
        return (
            "tool_call_truncated",
            "The Provider reached its output-token limit before completing this Tool "
            "Call. The Tool was not executed. Reissue the complete Tool Call.",
        )
    return (
        "tool_call_rejected",
        f"The Provider ended this turn with terminal outcome "
        f"{terminal_outcome or TERMINAL_OUTCOME_UNKNOWN!r}. The Tool was not executed.",
    )


async def _with_assistant_output_files(
    message: ChatMessage,
    *,
    run: Run,
    scope: OutputFileScope,
    preserve_after_cancel: bool,
) -> ChatMessage:
    """Attach resolved output files once at the canonical Assistant boundary."""
    if (
        message.output_files is not None
        or not isinstance(message.content, str)
        or ("file:" not in message.content and "attach:" not in message.content)
    ):
        return message

    content = message.content

    async def resolve_files() -> list[AssistantFileReference] | None:
        permissions = (
            await scope.refresh_permissions() if scope.refresh_permissions else scope.permissions
        )
        return await _OUTPUT_FILE_WORKERS.for_owner(run.id).run(
            resolve_assistant_file_references,
            content,
            cwd=scope.cwd,
            permissions=permissions,
            attachment_store=scope.attachment_store,
            ssh_directory=scope.ssh_directory,
        )

    output_files = await _finish_visible_boundary(
        resolve_files(),
        run,
        preserve_after_cancel,
    )
    return replace(message, output_files=output_files) if output_files is not None else message


def _usage_token_count(usage: Any, key: str) -> int:
    """Return one non-negative token count from a usage payload, else 0."""
    if not isinstance(usage, dict):
        return 0
    value = usage.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def tool_iteration_limit(maximum: int | None, run_limit: int | None) -> int | None:
    """Combine explicit Tool-round limits; ``None`` leaves the Run uncapped."""
    if maximum is None:
        return run_limit
    return maximum if run_limit is None else min(maximum, run_limit)
