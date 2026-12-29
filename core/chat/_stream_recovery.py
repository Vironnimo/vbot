"""Classify normalized stream failures for replay, continuation and route changes."""

from __future__ import annotations

import re
from enum import Enum
from typing import Any, Literal

from core.providers.errors import (
    NetworkError,
    ProviderAuthError,
    ProviderPartialResponseError,
    ProviderRateLimitError,
    ProviderStreamingUnsupportedError,
    ProviderTimeoutError,
    ProviderUsageLimitError,
)
from core.runs import (
    RunInterruptedError,
)
from core.utils.errors import ProviderError, VBotError

JsonObject = dict[str, Any]


class StreamingError(VBotError):
    """Base error for provider-agnostic streaming helpers."""


class StreamingDeltaError(StreamingError):
    """Raised when an adapter yields an invalid normalized streaming delta."""

    failure_class = "provider"


class StreamingRepetitionError(StreamingDeltaError):
    """Generation looped in one channel; the looping output was removed."""

    def __init__(self, channel: Literal["content", "reasoning"]) -> None:
        super().__init__(
            "The Model response was stopped after excessive repetition; "
            "the repeated output was omitted."
        )
        self.channel = channel


class StreamingChunkTimeoutError(StreamingError):
    """Raised when a provider stream stalls between chunks."""

    failure_class = "timeout"


class StreamingProgressTimeoutError(StreamingError):
    """Raised when heartbeats continue but the Model produces no delta."""

    failure_class = "timeout"


class StreamBrokenAfterToolCallsError(StreamingError):
    """A stream broke after some of its Tool Calls were handed out to run.

    ``response`` holds the output that arrived, with exactly the handed-out
    Tool Calls; a replay would run them twice, so the caller continues from it.
    """

    def __init__(self, cause: Exception, response: JsonObject) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.response = response


class StreamRecoveryAction(Enum):
    """What the chat loop should do when a streaming attempt breaks.

    The single, provider-agnostic vocabulary for stream-break recovery: deciding
    which action applies is :func:`decide_stream_recovery` (here); executing it —
    restarting, falling back to non-streaming, finalizing the partial answer,
    interrupting after bounded recovery, or re-raising — stays in the chat loop.
    """

    ACCEPT_COMPLETE = "accept_complete"
    RESTART = "restart"
    FALLBACK = "fallback"
    PRESERVE_PARTIAL = "preserve_partial"
    INTERRUPT = "interrupt"
    FAIL = "fail"


def decide_stream_recovery(
    error: Exception,
    *,
    can_restart: bool,
    has_partial_content: bool,
    finish_received: bool = False,
    fallback_follows: bool = False,
    tools_started: bool = False,
) -> StreamRecoveryAction:
    """Decide how to recover from a broken streaming attempt.

    Provider-agnostic: it reads only normalized vBot errors plus the attempt's
    state, so the same matrix holds for every adapter. Answer text blocks replay
    because a second attempt could duplicate user-visible output. Readable
    Reasoning and an in-flight Tool Call do not: neither has a Tool side effect,
    and both can be discarded before the attempt is retried.

    A normalized finish delta is the provider's logical completion boundary. A
    later transport error therefore cannot turn the completed response back into
    a partial one; the accumulated response is accepted as complete. Other
    Provider failures still follow their normal recovery policy after a finish.
    Before answer text a drop can otherwise be replayed cleanly: a
    streaming-unsupported error falls back to a non-streaming request, a
    restartable transient (transport/timeout drop or chunk stall) replays the
    whole stream while restarts remain and interrupts when that budget is
    exhausted; anything else fails. Once answer text has escaped, the stream is
    never replayed and accumulated content is preserved as an interrupted
    Assistant boundary. Transient failures permit same-Run continuation; fatal
    failures are raised after preserving that boundary. Started Tool Calls
    (``tools_started``) block replay the same way: a second attempt would run
    them again.

    A rate-limit failure fails immediately when another route of the Model
    fallback chain can take over (``fallback_follows``) instead of burning
    same-model restarts: quota pressure rarely clears within seconds. On the
    last route the Chat budget and Retry-After backoff apply.
    """
    if finish_received and isinstance(
        error,
        NetworkError
        | ProviderTimeoutError
        | StreamingChunkTimeoutError
        | StreamingProgressTimeoutError,
    ):
        return StreamRecoveryAction.ACCEPT_COMPLETE
    if not has_partial_content and not tools_started:
        if _is_streaming_fallback_error(error):
            return StreamRecoveryAction.FALLBACK
        if _is_stream_restartable_error(error):
            if fallback_follows and _is_rate_limit_error(error):
                # A retryable Provider failure still belongs to the Run-local
                # Model fallback policy; rate limits skip straight to it.
                return StreamRecoveryAction.FAIL
            if can_restart:
                return StreamRecoveryAction.RESTART
            # A retryable Provider failure still belongs to the Run-local Model
            # fallback policy once same-Model recovery is exhausted. Transport
            # and timeout failures become interruptions, which can also advance
            # the configured chain before ending the Run.
            if _is_model_fallback_trigger(error):
                return StreamRecoveryAction.FAIL
            return StreamRecoveryAction.INTERRUPT
        return StreamRecoveryAction.FAIL
    if _is_stream_restartable_error(error) or _is_streaming_fallback_error(error):
        return StreamRecoveryAction.PRESERVE_PARTIAL
    return StreamRecoveryAction.FAIL


def _is_streaming_fallback_error(error: Exception) -> bool:
    """Whether a streaming failure should fall back to a non-streaming request.

    Only ``ProviderStreamingUnsupportedError`` qualifies (a provider/model that
    cannot serve this request as a stream at all); the chat loop applies it only
    before any visible delta has been emitted.
    """
    return isinstance(error, ProviderStreamingUnsupportedError)


def _is_stream_restartable_error(error: Exception) -> bool:
    """Whether a streaming failure may be replayed as a fresh stream.

    True for retryable transport/timeout failures (``NetworkError``,
    ``ProviderTimeoutError``, retryable ``ProviderError``) and for a mid-stream
    chunk stall (``StreamingChunkTimeoutError``) — the provider went silent after
    the connect succeeded, which is exactly the transient "not yet visible" case
    the restart was built for (it carries no ``retryable`` attribute, so it is
    matched by type). The chat loop restarts from scratch only before answer
    text has been emitted, so the replay cannot duplicate an answer the user
    already saw — this is the streaming analogue of the
    streaming-to-non-streaming fallback.
    """
    if isinstance(error, (StreamingChunkTimeoutError, StreamingProgressTimeoutError)):
        return True
    return bool(getattr(error, "retryable", False))


def _is_model_fallback_trigger(error: Exception) -> bool:
    """Whether a propagated error should switch the agent to its fallback model.

    Retryable Provider errors propagate directly. Exhausted transport failures
    instead become RunInterruptedError, preserving their terminal cause when no
    configured fallback is available.
    """
    return isinstance(error, ProviderError) and error.retryable


def _is_rate_limit_error(error: Exception) -> bool:
    """Whether the failure is a provider rate limit (HTTP 429 family)."""
    return isinstance(error, ProviderRateLimitError)


# Message markers of a fatal error that is clearly model-scoped: the requested
# model is unknown, deactivated, or not served by this account. Deliberately
# narrow: billing and permission refusals are account-scoped, and
# content-policy and context-overflow fatals must never match, because
# switching models cannot fix them.
_MODEL_SCOPED_FATAL_MARKERS = (
    "model not found",
    "model_not_found",
    "unknown model",
    "no such model",
    "invalid model",
    "not a valid model",
)
_MISSING_MODEL = re.compile(r"""\bmodel(?:\s+[`"']?[\w./:@-]+[`"']?)?\s+does not exist\b""")


# Message markers of a fatal error scoped to the account behind a Connection:
# billing, quota and permission refusals. Another Connection can still serve.
_ACCOUNT_SCOPED_FATAL_MARKERS = (
    "payment_required",
    "payment required",
    "billing",
    "insufficient_quota",
    "insufficient quota",
    "insufficient credit",
    "insufficient balance",
    "credit_balance",
    "credit balance",
    "spend_limit",
    "spend limit",
    "usage_not_included",
    "permission_denied",
    "permission_error",
    "permission denied",
)


def model_fallback_scope(
    error: ProviderError | RunInterruptedError,
) -> Literal["route", "connection"] | None:
    """Which later routes of the Model fallback chain may take over after ``error``.

    ``"route"``: any later route. That holds for retryable ``ProviderError``
    failures (transient and provider-specific), exhausted
    provider/network/timeout interruptions, and fatal errors that are clearly
    model-scoped (404 or unknown-model wording): the binding itself is dead.
    Raw ``NetworkError`` must first exhaust same-Model recovery; a later route
    may use a different host, so its normalized interruption can advance.

    ``"connection"``: only routes on another Connection or account. That holds
    for auth failures, a reached usage limit, and billing, quota and permission
    refusals, which belong to the account behind the failed route's Connection.

    ``None``: no route. Streaming-unsupported and every other fatal class
    (context/token limits, content policy) would either fail again or silently
    change the outcome's meaning on another Model.
    """
    if isinstance(error, RunInterruptedError):
        return "route" if error.cause in {"provider", "network", "timeout"} else None
    if isinstance(error, ProviderStreamingUnsupportedError | ProviderPartialResponseError):
        return None
    if isinstance(error, ProviderAuthError | ProviderUsageLimitError):
        return "connection"
    if error.fallback_scope == "request":
        return None
    if error.fallback_scope is not None:
        return error.fallback_scope
    # A classified request rejection can mention a billing tier or Model in
    # its detail without making this a Connection or Model failure.
    if error.failure_class in {"rejected", "refused", "outcome_unknown"}:
        return None
    if error.retryable or getattr(error, "status_code", None) == 404:
        return "route"
    message = str(error).lower()
    if getattr(error, "status_code", None) == 402 or any(
        marker in message for marker in _ACCOUNT_SCOPED_FATAL_MARKERS
    ):
        return "connection"
    if any(marker in message for marker in _MODEL_SCOPED_FATAL_MARKERS) or _MISSING_MODEL.search(
        message
    ):
        return "route"
    return None
