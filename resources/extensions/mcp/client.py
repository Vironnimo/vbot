"""MCP connection lifecycle, bounded admission, recovery and call settlement."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from copy import deepcopy
from typing import Any

import anyio
from mcp import Client

from core.extensions.operations import ExtensionHost
from core.secrets.agent_secrets import EMPTY_MASKER, SecretMasker
from core.tools.tools import ToolContext

from ._callbacks import ServerRequests
from ._calls import _CURRENT_CALL, _Call
from ._calls import InvalidToolResultError as InvalidToolResultError
from ._calls import InvocationNotSentError as InvocationNotSentError
from ._calls import SubscriptionEndedError as SubscriptionEndedError
from ._calls import TaskAccessChangedError as TaskAccessChangedError
from ._calls import TaskInterruptedError as TaskInterruptedError
from ._calls import ToolChangedError as ToolChangedError
from ._calls import UnsupportedOperationError as UnsupportedOperationError
from ._dispatch import _LOGGER, EXPECTED_FAILURES, serve_calls
from ._dispatch import RETRYABLE_READ_STATUSES as RETRYABLE_READ_STATUSES
from ._events import ConnectionEvents
from ._invocation import CANONICAL_CONTEXT, RETAINED_CALL
from ._protocol import TASK_OPERATIONS as TASK_OPERATIONS
from ._protocol import ConnectionProtocol
from ._protocol import operation_schema as operation_schema
from ._protocol import unsupported_operations as unsupported_operations
from ._tasks import (
    TERMINAL_STATUSES,
    TaskRun,
    TaskUnknownError,
)
from ._transport import ConnectionTransport
from .interactions import InputRequests

CONNECTION_QUEUE_LIMIT = 64
# Calls one connection runs at the same time; further calls wait in its queue.
CONNECTION_CONCURRENCY = 8
MAX_READ_RETRIES = 3
READ_RETRY_BASE_SECONDS = 0.5
READ_OPERATIONS = frozenset(
    {
        "catalog",
        "resources/read",
        "prompts/get",
        "completion/complete",
        "ping",
        "tasks/get",
        "tasks/result",
        "tasks/list",
    }
)
CONNECTION_CLOSE_TIMEOUT_SECONDS = 15
# How long a connection that ends waits for its interrupted calls to stop, so their
# cancellation still reaches the server.
CALL_STOP_SECONDS = 5
# Automatic reconnects after an established connection was lost; later calls reconnect.
MAX_RECONNECTS = 3
# How often a task-backed Tool call resumes its server task after losing its connection.
MAX_TASK_RESUMES = 3

# Tests patch this seam instead of the process-wide ``asyncio.sleep``.
_sleep = asyncio.sleep


def _retry_delay(attempt: int) -> float:
    delay: float = READ_RETRY_BASE_SECONDS * (2**attempt) * random.uniform(0.5, 1.5)
    return delay


class ConnectionRunner:
    """One connection's lifecycle: one task owns each SDK connection from entry to exit.

    Calls run concurrently, up to ``CONNECTION_CONCURRENCY`` per connection, behind
    a bounded queue. A server request inside a call belongs to that call's Agent
    (``_attributed_context``). A connection that ends while calls run settles each
    of them as never sent or as unconfirmed; it never cancels its callers, and a
    mutation is never automatically replayed. A lost connection reconnects, and a
    task-backed Tool call it interrupted resumes its server task there.
    """

    def __init__(
        self,
        config: dict[str, Any],
        host: ExtensionHost,
        inputs: InputRequests,
        publish: Any,
        *,
        authorize: Callable[[ToolContext], Awaitable[tuple[str, ...] | None] | None] | None = None,
        masker: Callable[[], SecretMasker] = lambda: EMPTY_MASKER,
        on_change: Callable[[], None] | None = None,
        recovery: Any = None,
        preferred_transport: str | None = None,
    ) -> None:
        self.config = config
        self.active_transport = (
            (preferred_transport if preferred_transport in {"http", "sse"} else "http")
            if config["transport"] == "auto"
            else config["transport"]
        )
        self.host = host
        self.inputs = inputs
        self.publish = publish
        self._authorize = authorize
        self._recovery = recovery
        self.id = config["id"]
        self._on_change = on_change
        self._state = "disconnected"
        self.error: str | None = None
        self.client: Client | None = None
        self.catalog: dict[str, Any] = {}
        # Each connection task gets its own queue, shut down when that connection ends.
        self._queue: asyncio.Queue[_Call] = asyncio.Queue(CONNECTION_QUEUE_LIMIT)
        self._task: asyncio.Task[None] | None = None
        self._admission: anyio.CancelScope | None = None
        self._calls: set[_Call] = set()
        self._preserved_calls: set[tuple[str, str]] = set()
        self._ready = asyncio.Event()
        self._closing = False
        # Why the current connection was lost, once it was; and the task it ended.
        self._loss: str | None = None
        self._lost_owner: asyncio.Task[None] | None = None
        # Whether this connection's transport reports which requests it delivered,
        # and whether its HTTP client does so instead of its write stream.
        self._tracks_delivery = False
        self._events = ConnectionEvents(
            host,
            lambda: {**self.config, "transport": self.active_transport},
            masker=masker,
            invocation=self._event_context,
            on_stderr=self._stderr_changed,
        )
        self._protocol = ConnectionProtocol(self)
        self._transport = ConnectionTransport(self)
        self._requests = ServerRequests(
            self.id,
            host,
            inputs,
            self._events,
            self._attributed_context,
            config=lambda: self.config,
        )
        # Cancellations of kept server tasks, each waiting for a connection to send it.
        self._kept_cancels: set[asyncio.Task[None]] = set()
        # A failing stretch spans lazy reconnects until one connection comes up.
        self._failures = 0
        self._failing_since: float | None = None
        self._automatic = False
        self._reconnects = 0
        self._reconnect: asyncio.Task[None] | None = None

    @property
    def state(self) -> str:
        """``disconnected``, ``connecting``, ``connected`` or ``failed``."""
        return self._state

    @state.setter
    def state(self, value: str) -> None:
        changed = value != self._state
        self._state = value
        if changed and self._on_change is not None:
            self._on_change()

    def _stderr_changed(self) -> None:
        # A failed connection reports its stderr tail, which can still grow.
        if self._state == "failed" and self._on_change is not None:
            self._on_change()

    def start(self, *, automatic: bool = False) -> None:
        if self._task is not None and not self._task.done():
            return
        self._cancel_reconnect()
        self._closing = False
        self._automatic = automatic
        self._loss = None
        self._ready.clear()
        self.state = "connecting"
        self._queue = asyncio.Queue(CONNECTION_QUEUE_LIMIT)
        self._task = asyncio.create_task(self._run(), name=f"mcp:{self.id}")
        self._task.add_done_callback(self._finished)

    @staticmethod
    def _finished(task: asyncio.Task[None]) -> None:
        if not task.cancelled():
            task.exception()

    def preserve_task(self, context: ToolContext) -> None:
        """Keep an already issued native Task handle when the Extension shuts down."""
        self._preserved_calls.add((context.session_id, context.tool_call_id))
        for call in self._calls:
            if (
                call.context is not None
                and (call.context.session_id, call.context.tool_call_id)
                == (context.session_id, context.tool_call_id)
                and call.server_task is not None
            ):
                call.server_task.kept = True

    def _preserved(self, call: _Call) -> bool:
        return (
            call.context is not None
            and (call.context.session_id, call.context.tool_call_id) in self._preserved_calls
        )

    async def close(self) -> None:
        self._closing = True
        self._cancel_reconnect()
        self._ready.set()
        self._reject_queued()
        # Callers learn the outcome now: SDK teardown below may take long or hang.
        self._interrupt_calls()
        self.inputs.cancel_connection(self.id)
        if self._task is not None and not self._task.done():
            # Cancellation also interrupts handshakes and pending OAuth.
            self._task.cancel()
            # ``asyncio.wait`` bounds the wait even when the task ignores cancellation;
            # ``wait_for`` would keep waiting for the cancelled task to finish.
            done, _ = await asyncio.wait({self._task}, timeout=CONNECTION_CLOSE_TIMEOUT_SECONDS)
            if not done:
                # The closing flag already stops reconnects; the stuck task is left behind
                # so callers can still retire this connection's Tools.
                _LOGGER.warning(
                    "MCP connection did not stop within %ss; abandoning it (connection=%s)",
                    CONNECTION_CLOSE_TIMEOUT_SECONDS,
                    self.id,
                )
        self.state = "disconnected"

    def _reject_queued(self) -> None:
        """Release unsent calls even when SDK teardown cannot finish.

        Shutting the queue down first refuses callers still waiting for room, so
        nothing can join it after this drain. A read refused because its
        connection ended may run again on the next connection.
        """
        self._queue.shutdown()
        while True:
            try:
                call = self._queue.get_nowait()
            except asyncio.QueueShutDown, asyncio.QueueEmpty:
                return
            if not call.result.done():
                call.retry = not self._closing
                call.result.set_exception(
                    InvocationNotSentError(self.error or "MCP connection closed")
                )

    def _interrupt_calls(self) -> None:
        """Settle every running call of this connection and stop its task."""
        for call in tuple(self._calls):
            self._settle_interrupted(call)
            if call.task is not None:
                call.task.cancel()

    def _settle_interrupted(self, call: _Call, *, final: bool = False) -> None:
        """Settle *call*, which its connection's end interrupted, by what reached the server.

        Until the cause of a failed connection is known, the call stays pending
        unless *final*: the end of its connection task settles it with the cause.
        """
        if call.result.done():
            return
        if self._closing:
            if call.server_task is not None and call.server_task.recovering:
                # A saved handle outlives this runner: the next one reads it.
                call.server_task.kept = True
            call.result.set_exception(
                ValueError("The MCP connection was closed or reconfigured while the call ran")
                if call.possibly_sent
                else InvocationNotSentError(
                    "The MCP connection was closed or reconfigured before the call was sent"
                )
            )
            return
        if call.server_task is not None:
            # The server keeps its task without this connection: the call resumes it.
            call.server_task.kept = True
        reason = self._loss or (self.error if self.state == "failed" else None)
        if reason is None:
            if not final:
                return
            reason = self.error or "the MCP connection ended"
        call.retry = True
        call.result.set_exception(
            ValueError(f"The connection was lost while the call ran: {reason}")
            if call.possibly_sent
            else InvocationNotSentError(f"Connection lost: {reason}")
        )

    def status(self) -> dict[str, Any]:
        failed = self.state == "failed"
        return {
            "id": self.id,
            "state": self.state,
            "error": self.error,
            "problem": self._events.problem if failed else None,
            "stderr_tail": self._events.stderr_tail() if failed else [],
            "protocol_version": self.catalog.get("protocol_version"),
            "capabilities": self.catalog.get("capabilities", {}),
            "counts": {
                name: len(self.catalog.get(name, []))
                for name in ("tools", "resources", "resource_templates", "prompts")
            },
        }

    def events(self, after: int = 0) -> dict[str, Any]:
        """The connection's events after cursor *after*, with the count of dropped ones."""
        return self._events.read(after, operator=True)

    def redact(self, message: str) -> str:
        """*message* without the credentials of this connection."""
        return self._events.redact(message)

    def safe_error(self, error: BaseException) -> str:
        """*error* as one line naming its type, without the credentials of this connection."""
        return self._events.safe_error(error)

    async def invoke(
        self, operation: str, arguments: dict[str, Any], context: ToolContext | None = None
    ) -> dict[str, Any]:
        """Run *operation* on this connection, reconnecting it when it is not up.

        Raises ``InvocationNotSentError`` when nothing reached the server and
        ``ValueError`` when no result came back. A read that failed transiently or
        lost its connection runs again, at most ``MAX_READ_RETRIES`` times; a Tool
        call whose server task outlived its connection resumes that task.
        """
        for attempt in range(MAX_READ_RETRIES + 1):
            call = await self._submit(operation, arguments, context)
            try:
                return await call.result
            except ValueError as error:
                if call.server_task is not None and call.server_task.kept:
                    return await self._resume(call, error)
                if (
                    not call.retry
                    or operation not in READ_OPERATIONS
                    or attempt == MAX_READ_RETRIES
                    or self._closing
                ):
                    raise
            delay = _retry_delay(attempt)
            self._events.record("read_retry", {"operation": operation, "attempt": attempt + 1})
            await _sleep(delay)
        raise AssertionError("Read retry loop must return or raise")

    async def recover_task(
        self, run: TaskRun, context: ToolContext, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Read a persisted server task. This path never sends the original Tool call.

        Raises ``TaskInterruptedError`` while the task cannot be read: the server
        is unreachable or answers temporarily with an error, a sign-in is pending,
        or the connection ended. Any other error ends the wait and, like in
        ``_resume``, cancels a task that still runs. Withdrawn Tool access is
        such an end; the call itself ran, so it is not reported as unsent.
        """
        run.recovering = True
        run.kept = False
        try:
            call = await self._submit("tools/call", arguments, context, run)
        except InvocationNotSentError as error:
            raise TaskInterruptedError(str(error)) from error
        try:
            return await call.result
        except ValueError as error:
            unsent = error if isinstance(error, InvocationNotSentError) else None
            if (
                call.retry
                or run.kept
                or (unsent is not None and not unsent.denied and unsent.refused is None)
            ):
                raise TaskInterruptedError(str(error)) from error
            if isinstance(error, TaskUnknownError):
                raise ValueError(
                    "After vBot restarted, the MCP server no longer knew this call's "
                    f"background work: {self.redact(str(error))}"
                ) from None
            if run.state.status not in TERMINAL_STATUSES:
                self._forget_kept(run)
            if unsent is None:
                raise
            if unsent.denied:
                raise TaskAccessChangedError from error
            raise ValueError(str(error)) from error

    async def cancel_task(self, run: TaskRun) -> bool:
        """Ask the server to cancel a persisted task; return whether the request was sent."""
        try:
            await self.invoke("tasks/cancel", {"taskId": run.state.task_id})
        except InvocationNotSentError:
            return False
        except ValueError:
            # Best effort, like ``cancel_quietly``: the server may already have ended it.
            pass
        return True

    async def _resume(self, lost: _Call, error: ValueError) -> dict[str, Any]:
        """Wait on the next connection for the server task of *lost*, whose connection ended.

        A server keeps its task when a connection ends, so the call reads the same
        task again once the connection is back, at most ``MAX_TASK_RESUMES`` times.
        A server that no longer knows the task leaves the outcome unconfirmed. A
        call that stops waiting before it resumed the task cancels it.
        """
        run = lost.server_task
        assert run is not None
        for attempt in range(1, MAX_TASK_RESUMES + 1):
            self._events.record("task_resumed", {"task_id": run.state.task_id, "attempt": attempt})
            try:
                call = await self._submit(lost.operation, lost.arguments, lost.context, run)
            except asyncio.CancelledError:
                if not self._preserved(lost):
                    self._forget_kept(run)
                raise
            except InvocationNotSentError:
                # No connection came back.
                break
            try:
                return await call.result
            except asyncio.CancelledError:
                if run.kept and not self._preserved(lost):
                    # Cancelled before the call resumed the task.
                    self._forget_kept(run)
                raise
            except TaskUnknownError as unknown:
                raise ValueError(
                    f"{error}. After vBot reconnected, the MCP server no longer knew this "
                    f"call's background work: {self.redact(str(unknown))}"
                ) from None
            except InvocationNotSentError:
                # The resume never ran: refused, or its connection ended first.
                if not call.retry:
                    break
            except ValueError as failed:
                if not run.kept:
                    # The server's account of the task, or a failure on the new connection.
                    raise
                error = failed
        self._forget_kept(run)
        raise error

    def _forget_kept(self, run: TaskRun) -> None:
        """Cancel the kept server task of a call that stopped waiting, once a connection is up."""

        async def cancel() -> None:
            await self.cancel_task(run)

        task = asyncio.create_task(cancel(), name=f"mcp-task-cancel:{self.id}")
        self._kept_cancels.add(task)
        task.add_done_callback(self._kept_cancels.discard)

    async def _submit(
        self,
        operation: str,
        arguments: dict[str, Any],
        context: ToolContext | None,
        resumed: TaskRun | None = None,
    ) -> _Call:
        schema = None
        contract = (context.input_contract or context.result_contract) if context else None
        if (
            operation in {"tools/call", "prompts/get"}
            and resumed is None
            and context is not None
            and contract is not None
            and context.tool_name != f"mcp_{self.id}"
        ):
            # Use the schema the caller actually prepared. A catalog refresh can
            # run between dispatch and admission to the connection's queue.
            schema = deepcopy(contract.input_schema)
        elif operation == "tools/call" and resumed is None:
            schema = next(
                (
                    deepcopy(tool["inputSchema"])
                    for tool in self.catalog.get("tools", [])
                    if tool["name"] == arguments.get("name")
                ),
                None,
            )
        owner = await self._connected()
        call = _Call(
            self,
            operation,
            arguments,
            context,
            asyncio.get_running_loop().create_future(),
            delivered=not self._tracks_delivery,
            owner=owner,
            input_schema=schema,
            canonical_context=CANONICAL_CONTEXT.get() or context,
            retained=RETAINED_CALL.get(),
            server_task=resumed,
            resuming=resumed is not None,
        )
        try:
            # The queue belongs to the admitting connection: once that connection
            # ends, a call still waiting for room is refused, never sent later.
            await self._queue.put(call)
        except asyncio.QueueShutDown:
            call.retry = not self._closing
            call.result.set_exception(InvocationNotSentError(self.error or "MCP connection closed"))
        return call

    async def ensure_catalog(self) -> None:
        """Wait for the handshake's publication without listing a connected server twice."""
        if self.state != "connected" or not self.catalog:
            await self._connected()

    async def _connected(self) -> asyncio.Task[None]:
        """Wait until this connection is up, starting it when it is not running.

        The wait is bounded by the configured timeout. A connection lost while a
        call waits is replaced once: the call waits for its end and reconnects.
        """
        deadline = asyncio.get_running_loop().time() + self.config["timeout"]
        for _ in range(2):
            if self._closing:
                raise InvocationNotSentError("MCP connection is closing")
            if self._task is None or self._task.done():
                self.start()
            owner = self._task
            assert owner is not None
            try:
                async with asyncio.timeout_at(deadline):
                    await self._ready.wait()
            except TimeoutError:
                raise InvocationNotSentError(self._not_connected()) from None
            if self._closing:
                raise InvocationNotSentError("MCP connection is closing")
            if owner is self._task and not owner.done() and self.state == "connected":
                return owner
            if not (owner.done() and self._lost_owner is owner):
                break
        raise InvocationNotSentError(self.error or "MCP connection did not become ready")

    def _not_connected(self) -> str:
        """Why a call stopped waiting for the connection."""
        waited = f"MCP connection did not connect within {self.config['timeout']:g} seconds"
        if any(
            item["connection"] == self.id and item["kind"] == "oauth" for item in self.inputs.list()
        ):
            return f"{waited}: its sign-in is waiting for the user"
        return f"{waited}; last error: {self.error}" if self.error else waited

    async def _run(self) -> None:
        established = False
        try:
            async with AsyncExitStack() as stack:
                await self._transport.negotiate(stack, Client)
                assert self.client is not None
                self._protocol._check_results(self.client)
                self._protocol._task_owners.clear()
                self._protocol._transport_warned = False
                self._protocol._catalog_stale = False
                await self._protocol._refresh()
                self.state = "connected"
                if self._protocol._catalog_stale:
                    self._protocol._catalog_changed()
                self.error = None
                self._reconnects = 0
                self._log_connected()
                established = True
                self._ready.set()
                self._protocol._subscriptions["catalog"] = asyncio.create_task(
                    self._protocol._watch_catalog(), name=f"mcp-catalog-watch:{self.id}"
                )
                # A server forgets subscriptions with its session; a failure is a
                # ``subscription_failed`` event and the next connection tries again.
                for uri in self._protocol._resource_subscriptions:
                    self._protocol._watch(uri)
                try:
                    with anyio.CancelScope() as admission:
                        self._admission = admission
                        await serve_calls(self, CONNECTION_CONCURRENCY)
                finally:
                    self._admission = None
                    await self._stop_work()
        except asyncio.CancelledError:
            raise
        except (Exception, BaseExceptionGroup) as error:
            self._events.diagnose(error)
            expected = self._expected(error)
            if self._loss is None:
                self.state = "failed"
                self.error = self.safe_error(error)
                self._events.record("connection_failed", {"error": self.error})
                self._log_failed(expected=expected)
            elif not expected:
                _LOGGER.error(
                    "MCP connection crashed (connection=%s): %s", self.id, self.safe_error(error)
                )
            if not expected:
                raise
        finally:
            self.client = None
            self._ready.set()
            self._reject_queued()
            for call in tuple(self._calls):
                self._settle_interrupted(call, final=True)
                if call.task is None or call.task.done():
                    self._calls.discard(call)
            current = asyncio.current_task()
            if (
                not self._closing
                and (established or self._automatic)
                and (current is None or not current.cancelling())
            ):
                self._schedule_reconnect()

    async def _stop_work(self) -> None:
        """Stop the calls and background work of a connection that is ending.

        Its calls are settled first; then their tasks get a short time to stop
        while the transport still carries their cancellation to the server.
        """
        self._reject_queued()
        self._interrupt_calls()
        tasks: set[asyncio.Task[Any]] = {call.task for call in self._calls if call.task is not None}
        background = [
            *self._protocol._subscriptions.values(),
            *(task for task, _ in self._protocol._resource_watches.values()),
        ]
        self._protocol._subscriptions.clear()
        self._protocol._resource_watches.clear()
        self._protocol._legacy_unsubscribes.clear()
        for task in background:
            task.cancel()
        tasks.update(background)
        deadline = asyncio.get_running_loop().time() + CALL_STOP_SECONDS
        if tasks:
            await asyncio.wait(tasks, timeout=CALL_STOP_SECONDS)
        # Stopped calls ask the server to cancel their tasks meanwhile; the
        # transport ends after this, so later cancellations could not be sent.
        if self._protocol._task_cancels:
            remaining = deadline - asyncio.get_running_loop().time()
            await asyncio.wait(set(self._protocol._task_cancels), timeout=max(0.0, remaining))
            for task in self._protocol._task_cancels:
                task.cancel()

    def _lose(self, reason: str) -> None:
        """End the current connection, which can no longer serve calls, because of *reason*."""
        owner = self._task
        if (
            self._closing
            or self._loss is not None
            or self.state != "connected"
            or owner is None
            or owner.done()
        ):
            return
        self._loss = reason
        self._lost_owner = owner
        self.state = "failed"
        self.error = f"Connection lost: {reason}"
        # An earlier failure's cause no longer applies; the error that ends
        # the connection's task, if any, is diagnosed next.
        self._events.diagnose(None)
        self._ready.clear()
        self._events.record("connection_failed", {"error": self.error})
        self._log_failed(expected=True)
        self._reject_queued()
        self._interrupt_calls()
        # Closing the queue cannot wake a dequeued authorization or a wait
        # for a concurrency slot. Exit admission so the SDK owner can reconnect.
        if self._admission is not None:
            self._admission.cancel()

    def _schedule_reconnect(self) -> None:
        if self._reconnects >= MAX_RECONNECTS:
            return
        delay = _retry_delay(self._reconnects)
        self._reconnects += 1
        self._reconnect = asyncio.create_task(
            self._reconnect_after(delay), name=f"mcp-reconnect:{self.id}"
        )

    async def _reconnect_after(self, delay: float) -> None:
        await _sleep(delay)
        self._reconnect = None
        if not self._closing:
            self.start(automatic=True)

    def _cancel_reconnect(self) -> None:
        if self._reconnect is not None and self._reconnect is not asyncio.current_task():
            self._reconnect.cancel()
        self._reconnect = None

    def _log_connected(self) -> None:
        """Log a connection that came up: a start, or the end of a failing stretch."""
        tools = len(self.catalog.get("tools", []))
        if self._failing_since is None:
            _LOGGER.info("MCP connection established (connection=%s tools=%d)", self.id, tools)
            return
        _LOGGER.info(
            "MCP connection recovered (connection=%s tools=%d failures=%d down_for=%.1fs)",
            self.id,
            tools,
            self._failures,
            time.monotonic() - self._failing_since,
        )
        self._failures = 0
        self._failing_since = None

    def _log_failed(self, *, expected: bool) -> None:
        """Log an expected failure once per failing stretch; a crash always logs."""
        self._failures += 1
        repeated = self._failing_since is not None
        if not repeated:
            self._failing_since = time.monotonic()
        if not expected:
            _LOGGER.error("MCP connection crashed (connection=%s): %s", self.id, self.error)
        elif repeated:
            _LOGGER.debug(
                "MCP connection failed again (connection=%s failures=%d): %s",
                self.id,
                self._failures,
                self.error,
            )
        else:
            _LOGGER.warning("MCP connection failed (connection=%s): %s", self.id, self.error)

    async def _authorized_tools(self, context: ToolContext) -> tuple[str, ...] | None:
        check = self._authorize(context) if self._authorize is not None else None
        return await check if check is not None else None

    def _event_context(self) -> ToolContext | None:
        # A sole active caller is insufficient: a delayed notification or stderr
        # line can come from any earlier call on the shared connection.
        call = _CURRENT_CALL.get()
        return (
            call.context
            if call is not None and call.runner is self and call in self._calls
            else None
        )

    def _attributed_context(self) -> ToolContext | None:
        """The Agent call a server request belongs to, or ``None`` for no Agent.

        A request the transport carries inside a call (current-protocol input
        requests, Streamable HTTP responses of that call) belongs to that call;
        otherwise to the only call in flight; otherwise to none.
        """
        call = _CURRENT_CALL.get()
        if call is not None and call.runner is self:
            return call.context if call in self._calls else None
        if len(self._calls) == 1:
            return next(iter(self._calls)).context
        return None

    @staticmethod
    def _expected(error: BaseException) -> bool:
        if isinstance(error, BaseExceptionGroup):
            return all(ConnectionRunner._expected(item) for item in error.exceptions)
        return isinstance(error, EXPECTED_FAILURES)
