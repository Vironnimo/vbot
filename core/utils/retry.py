"""Async retry utility with exponential backoff and jitter.

Retries async callables on *retryable* errors only.  An error is retryable
when its ``retryable`` attribute is ``True``.  Auth errors, validation
errors, and other fatal errors are re-raised immediately.

Usage::

    result = await retry_async(fetch_data, url)

The function retries up to ``MAX_RETRIES`` times with exponential backoff
(initial delay ``INITIAL_DELAY_SECONDS``, factor ``BACKOFF_FACTOR``) plus
random jitter to avoid thundering-herd effects.

When a retryable error carries a ``retry_after`` hint (parsed from a provider's
``Retry-After`` response header or a 429's reported rate-limit reset, see
``core.utils.http_status``), it is honored as a *floor* over the computed
backoff — capped at ``MAX_RETRY_AFTER_SECONDS`` so a buggy or hostile header
cannot stall an interactive request indefinitely. Retrying earlier than the
provider asked tends to earn another 429, so we never wait less than the hint.
"""

import asyncio
import random
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal

from core.utils.errors import ProviderError, VBotError
from core.utils.logging import get_logger

_LOGGER = get_logger("utils.retry")

# Tests patch this seam instead of the process-wide ``asyncio.sleep``.
_sleep = asyncio.sleep

MAX_RETRIES = 3
INITIAL_DELAY_SECONDS = 1.0
BACKOFF_FACTOR = 2
JITTER_FACTOR = 0.5
# Upper bound on the server-supplied floor before bounded jitter is added. This
# keeps malformed hints bounded without collapsing every client onto one delay.
MAX_RETRY_AFTER_SECONDS = 60.0


@dataclass(frozen=True)
class RetryNotice:
    """One scheduled retry, before or after its backoff wait."""

    error: Exception
    attempt: int
    max_attempts: int
    delay_seconds: float
    waiting: bool


type TransportPhase = Literal[
    "http_prepare_upload", "http_upload", "http_wait_headers", "websocket_send", "websocket_wait"
]
type TransportObserver = Callable[[TransportPhase, float, float], None]
# Milliseconds the Provider itself reports for its answer: ``total_ms`` and ``generating_ms``.
type ProviderTimesObserver = Callable[[dict[str, float]], None]
type PayloadObserver = Callable[[dict[str, int | str]], TransportObserver | None]


@dataclass
class _RetryOwner:
    # A Tool or long-lived native process can inherit the calling context. Only
    # the requesting task owns this attempt; its scope releases the callback.
    task: asyncio.Task[Any] | None
    on_restart: Callable[[], None] | None
    on_packet: Callable[[], None] | None
    on_payload: PayloadObserver | None
    on_response_start: Callable[[], None] | None
    on_provider_times: ProviderTimesObserver | None
    active: bool = True


_retry_owner: ContextVar[_RetryOwner | None] = ContextVar("retry_owner", default=None)


def request_attempt_restarted() -> None:
    """Start a fresh measurement before a transparent protocol resend."""
    scope = _retry_owner.get()
    if scope is not None and scope.on_restart is not None and scope.task is asyncio.current_task():
        scope.on_restart()


def stream_packet_received() -> None:
    """Timestamp one transport read before its contents fan out into Model deltas."""
    scope = _retry_owner.get()
    if scope is not None and scope.on_packet is not None and scope.task is asyncio.current_task():
        scope.on_packet()


def stream_response_started() -> None:
    """Report the first accepted response event, excluding transport and rejection packets."""
    scope = _retry_owner.get()
    if (
        scope is not None
        and scope.on_response_start is not None
        and scope.task is asyncio.current_task()
    ):
        started, scope.on_response_start = scope.on_response_start, None
        started()


def provider_times_reported(times: dict[str, float]) -> None:
    """Report how long the Provider says it worked on its answer."""
    scope = _retry_owner.get()
    if (
        scope is not None
        and scope.on_provider_times is not None
        and scope.task is asyncio.current_task()
    ):
        scope.on_provider_times(times)


def request_payload_dispatched(
    *,
    transport: Literal["http", "websocket"],
    encoding: Literal["identity", "gzip", "zstd", "deflate"],
    json_bytes: int,
    payload_bytes: int,
    continued: bool = False,
) -> TransportObserver | None:
    """Report a dispatch and bind its timing observer before any transport task handoff."""
    scope = _retry_owner.get()
    if scope is not None and scope.on_payload is not None and scope.task is asyncio.current_task():
        return scope.on_payload(
            {
                "transport": transport,
                "encoding": encoding,
                "continuation": "previous_response_id" if continued else "full",
                "json_bytes": json_bytes,
                "payload_bytes": payload_bytes,
            }
        )
    return None


@contextmanager
def caller_owns_retries(
    on_restart: Callable[[], None] | None = None,
    *,
    on_packet: Callable[[], None] | None = None,
    on_payload: PayloadObserver | None = None,
    on_response_start: Callable[[], None] | None = None,
    on_provider_times: ProviderTimesObserver | None = None,
) -> Iterator[None]:
    """Use one operation attempt when the caller owns end-to-end recovery.

    The optional observers see this task's protocol-specific repairs and I/O. Detached
    Tasks and other Runs cannot reset its measurement.
    """
    scope = _RetryOwner(
        asyncio.current_task()
        if on_restart or on_packet or on_payload or on_response_start or on_provider_times
        else None,
        on_restart,
        on_packet,
        on_payload,
        on_response_start,
        on_provider_times,
    )
    with _retry_owner.set(scope):
        try:
            yield
        finally:
            scope.active = False
            scope.on_payload = None
            scope.on_response_start = None
            scope.on_provider_times = None
            scope.on_packet = None
            scope.on_restart = None
            scope.task = None


def compute_retry_delay(
    attempt: int,
    *,
    initial_delay: float = INITIAL_DELAY_SECONDS,
    retry_after: float | None = None,
) -> tuple[float, bool]:
    """Return the backoff delay for *attempt* and whether Retry-After was honored.

    One home for the backoff math shared by ``retry_async`` and the HTTP tools'
    internal retry loops: exponential backoff with jitter, with a server
    ``retry_after`` hint honored as a floor (never wait less than the server
    asked) and capped at ``MAX_RETRY_AFTER_SECONDS``.

    Args:
        attempt: Zero-based retry attempt number.
        initial_delay: Base delay in seconds for the first retry.
        retry_after: Optional server-requested wait in seconds.

    Returns:
        ``(delay_seconds, honored_retry_after)``.
    """
    base_delay = initial_delay * (BACKOFF_FACTOR**attempt)
    jitter = random.uniform(0, base_delay * JITTER_FACTOR)
    delay = base_delay + jitter
    if retry_after is not None:
        retry_after_floor = min(float(retry_after), MAX_RETRY_AFTER_SECONDS)
        if retry_after_floor > base_delay:
            return retry_after_floor + jitter, True
    return delay, False


async def sleep_for_retry(attempt: int, retry_after: float | None = None) -> None:
    """Sleep the backoff delay for *attempt*, honoring a ``retry_after`` floor.

    The one-line wrapper the HTTP tools' hand-rolled retry loops share instead of
    each spelling out ``compute_retry_delay`` + ``asyncio.sleep``.
    """
    delay, _ = compute_retry_delay(attempt, retry_after=retry_after)
    await _sleep(delay)


def _failure_label(error: Exception) -> str:
    """Keep useful transport facts without logging a service's response text."""
    kind = type(error).__name__
    if isinstance(error, ProviderError) and isinstance(error.status_code, int):
        return f"{kind} HTTP {error.status_code}"
    return kind


async def retry_async[T](
    async_fn: Callable[..., Awaitable[T]],
    *args: Any,
    max_retries: int = MAX_RETRIES,
    initial_delay: float = INITIAL_DELAY_SECONDS,
    **kwargs: Any,
) -> T:
    """Call *async_fn* with retries on retryable errors.

    Args:
        async_fn: Async callable to execute.
        *args: Positional arguments forwarded to *async_fn*.
        max_retries: Maximum number of retry attempts.
        initial_delay: Base delay in seconds for the first retry.
        **kwargs: Keyword arguments forwarded to *async_fn*.

    Returns:
        The return value of *async_fn* on the first successful call.

    Raises:
        The original exception if it is not retryable.
        The last retryable exception if all retries are exhausted. Every
        ``VBotError`` carries this loop's one-based ``attempts_made`` count.
    """
    if (owner := _retry_owner.get()) is not None and owner.active:
        max_retries = 0
    for attempt in range(max_retries + 1):
        try:
            return await async_fn(*args, **kwargs)
        except Exception as error:
            if isinstance(error, VBotError):
                error.attempts_made = attempt + 1
            if not getattr(error, "retryable", False):
                raise
            if attempt < max_retries:
                retry_after = getattr(error, "retry_after", None)
                if not isinstance(retry_after, (int, float)):
                    retry_after = None
                delay, honored_retry_after = compute_retry_delay(
                    attempt, initial_delay=initial_delay, retry_after=retry_after
                )
                _LOGGER.debug(
                    "Retryable error on attempt %d/%d (%s) retrying in %.2fs%s",
                    attempt + 1,
                    max_retries + 1,
                    _failure_label(error),
                    delay,
                    " (honoring the server's requested wait)" if honored_retry_after else "",
                )
                await _sleep(delay)
                continue

            if max_retries > 0:
                # A single attempt retried nothing; its caller logs what it catches.
                _LOGGER.warning(
                    "Retries exhausted after %d attempts (%s)",
                    max_retries + 1,
                    _failure_label(error),
                )
            # Don't keep a separate reference to the failure in its own traceback.
            raise

    raise AssertionError("max_retries must be non-negative")
