"""Bounded dequeue, live authorization and settlement of each MCP request."""

from __future__ import annotations

import asyncio
import logging
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import anyio
import httpx2
import mcp.types as types
from mcp.client.auth import OAuthFlowError
from mcp.shared.exceptions import MCPError

from core.database import DatabaseUnavailableError
from core.utils.errors import VBotError

from ._calls import (
    _CURRENT_CALL,
    InvalidToolResultError,
    InvocationNotSentError,
    SubscriptionEndedError,
    TaskAccessChangedError,
    ToolChangedError,
    _Call,
)
from ._tasks import TaskEndedError, TaskUnknownError

if TYPE_CHECKING:
    from .client import ConnectionRunner

RETRYABLE_READ_STATUSES = frozenset({429, 500, 502, 503, 504})
_LOGGER = logging.getLogger("vbot.extensions.mcp")
# A failed sign-in (``OAuthFlowError``) is expected too: SDK 2.2 also raises it when the
# server's OAuth metadata answers with 5xx/429 or names another issuer.
EXPECTED_FAILURES = (
    ValueError,
    OSError,
    TimeoutError,
    MCPError,
    OAuthFlowError,
    httpx2.HTTPError,
    anyio.EndOfStream,
    anyio.BrokenResourceError,
    anyio.ClosedResourceError,
)


async def serve_calls(runner: ConnectionRunner, concurrency: int) -> None:
    slots = asyncio.Semaphore(concurrency)
    while not runner._closing:
        await slots.acquire()
        try:
            call = await runner._queue.get()
        except asyncio.QueueShutDown:
            slots.release()
            return
        if call.result.done():
            # Its caller stopped waiting while it was queued.
            slots.release()
            continue
        if call.context is not None and runner._authorize is not None:
            try:
                call.allowed_tools = await runner._authorized_tools(call.context)
            except (ValueError, VBotError) as error:
                # Unreadable settings are no decision about the access.
                call.retry = isinstance(error, DatabaseUnavailableError)
                if not call.result.done():
                    # A resumed task already ran. Losing its Tool revokes access
                    # to its reply; it must not be reported as an unsent call.
                    if isinstance(error, ToolChangedError) and not call.resuming:
                        call.result.set_exception(error)
                    else:
                        call.result.set_exception(InvocationNotSentError(str(error), denied=True))
                slots.release()
                continue
            except BaseException:
                # Dequeue removed this call from the queue, but it has not
                # joined _calls yet. Settle it even when authorization fails
                # unexpectedly and ends the connection.
                if not call.result.done():
                    call.result.set_exception(
                        InvocationNotSentError(
                            "MCP connection closed before authorization finished"
                        )
                    )
                slots.release()
                raise
        if call.result.done() or not _serving(call):
            if not call.result.done():
                call.retry = not runner._closing
                call.result.set_exception(
                    InvocationNotSentError("MCP connection closed before the call was sent")
                )
            slots.release()
            continue
        _start(call, slots)


def _start(call: _Call, slots: asyncio.Semaphore) -> None:
    runner = call.runner
    task = asyncio.create_task(_run_call(call), name=f"mcp-call:{runner.id}:{call.operation}")
    call.task = task
    runner._calls.add(call)

    def cancel(result: asyncio.Future[dict[str, Any]]) -> None:
        # Its caller was cancelled: cancel the request so the server stops too.
        if result.cancelled():
            task.cancel()

    def finished(_: asyncio.Task[None]) -> None:
        slots.release()
        owner = call.owner
        if not call.result.done() and owner is not None and not owner.done():
            # Its connection failed without a known cause yet; the end of the
            # connection task settles it.
            return
        runner._settle_interrupted(call, final=True)
        runner._calls.discard(call)
        if not runner._closing and not runner._calls and owner is runner._task:
            # Inputs a finished call's server still waits for have no one to answer.
            # Close already cancelled this runner's inputs; a late callback
            # must not cancel those of a replacement with the same id.
            runner.inputs.cancel_connection(runner.id)

    call.result.add_done_callback(cancel)
    task.add_done_callback(finished)


async def _run_call(call: _Call) -> None:
    runner = call.runner
    # Each task runs in its own context copy: this marks only this call.
    _CURRENT_CALL.set(call)
    argument_secrets = (
        call.context.external_secret_values | call.context.prepared_secret_literals.keys()
        if call.context is not None
        else frozenset()
    )
    # A connection Tool can substitute values before dispatching the remote Tool.
    if call.canonical_context is not None:
        argument_secrets |= call.canonical_context.external_secret_values
        argument_secrets |= call.canonical_context.prepared_secret_literals.keys()
    if argument_secrets:
        runner._events.remember_argument_secrets(frozenset(argument_secrets))
    try:
        if call.resuming:
            value = await runner._protocol._resume_task(call)
        else:
            value = await runner._protocol._perform(call.operation, call.arguments, call.context)
    except asyncio.CancelledError:
        if (
            not call.result.done()
            and runner._admission is not None
            and _serving(call)
            and call.owner is not None
            and not call.owner.cancelling()
        ):
            # The request itself ended while its caller and connection are
            # still live. Neither will settle this future on its behalf.
            detail = "The MCP request was cancelled"
            runner._events.record("request_failed", {"operation": call.operation, "error": detail})
            call.result.set_exception(
                ValueError(detail)
                if call.possibly_sent
                else InvocationNotSentError(detail, cancelled=True)
            )
        else:
            runner._settle_interrupted(call)
        raise
    except Exception as error:
        _fail(call, error)
    else:
        if not call.result.done():
            call.result.set_result(value)
    if call.context is not None and _serving(call):
        try:
            # The server reads the roots again: none belong to it after the call.
            await runner._protocol._notify_roots_changed()
        except EXPECTED_FAILURES as error:
            runner._events.record("request_failed", {"operation": "roots", "error": str(error)})


def _serving(call: _Call) -> bool:
    runner = call.runner
    return (
        not runner._closing
        and runner._loss is None
        and runner.state == "connected"
        and call.owner is runner._task
    )


def _fail(call: _Call, error: Exception) -> None:
    runner = call.runner
    safe = runner.safe_error(error)
    runner._events.record("request_failed", {"operation": call.operation, "error": safe})
    if call.result.done():
        return
    if isinstance(
        error,
        InvalidToolResultError
        | TaskAccessChangedError
        | TaskEndedError
        | TaskUnknownError
        | InvocationNotSentError
        | SubscriptionEndedError,
    ):
        # The server's own account of the call, or vBot's refusal to send it,
        # whatever happens to the connection.
        if isinstance(error, TaskUnknownError):
            # An overloaded or restarting server says nothing about the task.
            call.retry = call.http_status in RETRYABLE_READ_STATUSES
        call.result.set_exception(error)
        return
    owner = call.owner
    if (
        runner._closing
        or runner._loss is not None
        or owner is None
        or owner.done()
        or owner.cancelling()
    ):
        # Its connection is ending: the outcome depends on what reached the server.
        runner._settle_interrupted(call)
        return
    if not runner._expected(error):
        _LOGGER.error(
            "MCP call failed unexpectedly (connection=%s operation=%s): %s",
            runner.id,
            call.operation,
            safe,
            exc_info=(RuntimeError, RuntimeError(safe), error.__traceback__),
        )
    status = call.http_status
    call.retry = (
        isinstance(error, OSError | TimeoutError)
        or status in RETRYABLE_READ_STATUSES
        or (
            isinstance(error, httpx2.HTTPError)
            and (
                not isinstance(error, httpx2.HTTPStatusError)
                or error.response.status_code in RETRYABLE_READ_STATUSES
            )
        )
    )
    if (
        call.server_task is not None
        and call.server_task.recovering
        and isinstance(error, MCPError)
        and error.code in {types.CONNECTION_CLOSED, types.REQUEST_TIMEOUT}
    ):
        # No answer came back about a task that can be read again.
        call.retry = True
    if status is not None and status < 500 and not call.delivered:
        # Every request of the call was redirected or refused, none processed.
        call.result.set_exception(
            InvocationNotSentError(runner.redact(_refusal(status, error)), refused=status)
        )
        return
    call.result.set_exception(ValueError(safe))


def _refusal(status: int, error: Exception) -> str:
    """The server's HTTP *status* answer to a call, with its JSON-RPC error message if any."""
    try:
        text = f"HTTP {status} {HTTPStatus(status).phrase}"
    except ValueError:
        text = f"HTTP {status}"
    # The SDK turns an answer without a JSON-RPC error into this placeholder.
    if isinstance(error, MCPError) and error.message != "Server returned an error response":
        text += f": {error.message}"
    return text
