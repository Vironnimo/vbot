"""Deferred MCP outcomes, using the Extension host's Session receipt delivery."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Collection, Coroutine
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from core.database import DatabaseUnavailableError
from core.secrets.store import SecretStoreError
from core.tools.tools import ToolContext, tool_failure, tool_success

from ._discovery import remote_tool_name
from ._invocation import CANONICAL_CONTEXT, RETAINED_CALL, RetainedCall
from ._recovery import (
    Finish,
    TaskRecovery,
    configuration_hash,
    recovery_arguments,
    retry_storage,
    unknown_outcome,
)
from .content import outcome_preview

if TYPE_CHECKING:
    from ._tasks import TaskRun
    from .client import ConnectionRunner

FOREGROUND_WAIT_SECONDS = 15

_CANCELLED = unknown_outcome("cancellation was requested; remote effects may already exist")
_CANCEL_UNSENT = unknown_outcome(
    "the cancellation could not be sent to the MCP server, so the call can still be running"
)
_wait = asyncio.wait
_sleep = asyncio.sleep


@dataclass
class _Pending:
    runner: ConnectionRunner
    context: ToolContext
    invocation: asyncio.Task[dict[str, Any]]
    persisted: asyncio.Event
    read_tool: str | None
    # The saved server task a wait resumed after a restart reads.
    run: TaskRun | None = None
    # The outcome if the wait is cancelled.
    cancelled: dict[str, Any] = field(default_factory=lambda: _CANCELLED)


class BackgroundCalls:
    """The MCP owner of waits that outlive their initial Tool Result.

    Receipt validity, Session routing, final-delivery deduplication and wakeup belong
    to the host. This owner retains MCP outcomes and native server-task handles only.
    """

    def __init__(self, recovery: TaskRecovery, finish: Finish) -> None:
        self.recovery = recovery
        self.host = recovery.host
        self.finish = finish
        self._pending: dict[str, _Pending] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._connections: dict[str, str] = {}
        self._cancellations: set[str] = set()
        # The connection configuration of each call taken over after a restart.
        self._resumed: dict[str, str] = {}
        self._closed = False

    async def invoke(
        self, runner: ConnectionRunner, context: ToolContext, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        canonical = CANONICAL_CONTEXT.get() or context
        if canonical.was_cancelled_by_user():
            return tool_failure(
                "cancelled_by_user", "The user stopped the call before it was sent."
            )
        # A program waits for the complete result. Only a durable Session call
        # can hand its wait over to a background worker.
        defer = self.host.defer_tool_call
        database = self.recovery.database
        if (
            context.programmatic
            or database is None
            or self.host.restore_tool_call is None
            or self.host.deliver_tool_outcome is None
            or canonical.result_persisted_hook is None
        ):
            defer = None
        retained = RetainedCall() if context.programmatic or defer is not None else None
        token = RETAINED_CALL.set(retained)
        try:
            invocation = asyncio.create_task(
                runner.invoke("tools/call", arguments, context), name=f"mcp-wait:{runner.id}"
            )
        finally:
            RETAINED_CALL.reset(token)
        persisted = asyncio.Event()

        def cancel_unpublished() -> None:
            if not persisted.is_set():
                invocation.cancel()
                # A cancelled Run can store an interruption in place of the
                # pending result. Its receipt still owns a Note without a wakeup.
                persisted.set()

        receipt = None
        detached = False
        try:
            canonical.on_cancel(cancel_unpublished)
            if canonical.was_cancelled_by_user() or canonical.is_cancelled():
                cancel_unpublished()
            if defer is None or database is None:
                return await self.finish(runner, context, arguments, invocation)
            done, _ = await _wait({invocation}, timeout=FOREGROUND_WAIT_SECONDS)
            if done or persisted.is_set():
                return await self.finish(runner, context, arguments, invocation)
            receipt = await defer(canonical)
            if receipt is None:
                # A caller without a durable Session must keep ownership of its wait.
                return await self.finish(runner, context, arguments, invocation)
            assert retained is not None
            retained.receipt_id = receipt
            self.recovery.deferred_receipts.add(receipt)
            # From here on the outcome belongs to the receipt: a shutdown or connection
            # change during the writes below must find the call.
            controls = canonical.can_call("background_tasks")
            pending = _Pending(
                runner, context, invocation, persisted, "background_tasks" if controls else None
            )
            self._pending[receipt] = pending
            literals = await self.recovery.seal_literals(receipt, "protected_calls", context)
            # Delivery retries must reproduce the very same Note across restarts.
            saved = json.dumps({"name": arguments["name"], "background_tasks": controls})
            await database.write_async(
                lambda connection: connection.execute(
                    "INSERT INTO protected_calls(receipt_id,connection_id,configuration_hash,"
                    "arguments_json,sealed_literals) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(receipt_id) DO NOTHING",
                    (
                        receipt,
                        runner.id,
                        configuration_hash(runner.config),
                        saved,
                        literals,
                    ),
                )
            )
            canonical.after_result_persisted(persisted.set)
            detached = True
            if self._closed:
                # Shutdown came first: the saved receipt delivers after the restart.
                await self._preserve(receipt, pending)
                self._pending.pop(receipt, None)
            else:
                self._start(receipt, runner.id, self._complete(receipt, pending, arguments))
            return tool_success(
                {
                    "state": "running",
                    "result_id": receipt,
                    "message": (
                        "The call is still running in the background. Its final result will "
                        "arrive in this Session. Do not repeat the call while it is running."
                    ),
                    **(
                        {"stop": {"tool": "background_tasks", "action": "stop", "id": receipt}}
                        if controls
                        else {}
                    ),
                }
            )
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if (
                persisted.is_set()
                and invocation.cancelled()
                and task is not None
                and not task.cancelling()
            ):
                return unknown_outcome(
                    "cancellation was requested and remote effects can already exist"
                )
            raise
        finally:
            if not detached and receipt is not None:
                self._pending.pop(receipt, None)
            if not detached and not invocation.done():
                invocation.cancel()
                await asyncio.gather(invocation, return_exceptions=True)

    def _start(self, receipt: str, connection: str, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work, name=f"mcp-background:{connection}")
        self._workers[receipt] = task
        self._connections[receipt] = connection

        def finished(task: asyncio.Task[None]) -> None:
            if self._workers.get(receipt) is task:
                self._workers.pop(receipt, None)
                self._pending.pop(receipt, None)
                self._connections.pop(receipt, None)
                self._cancellations.discard(receipt)
                self._resumed.pop(receipt, None)
            if not task.cancelled() and (error := task.exception()) is not None:
                self.recovery.logger.error(
                    "MCP background outcome failed (error_type=%s)", type(error).__name__
                )

        task.add_done_callback(finished)

    async def _complete(self, receipt: str, pending: _Pending, arguments: dict[str, Any]) -> None:
        # The result payload hook belongs to the already returned Tool Result.
        context = replace(pending.context, result_payload_hook=None, result_persisted_hook=None)
        try:
            outcome = await self.finish(pending.runner, context, arguments, pending.invocation)
        except asyncio.CancelledError:
            if self._closed:
                raise
            outcome = pending.cancelled
        outcome = await self._save(receipt, outcome, context)
        await pending.persisted.wait()
        await self._deliver(receipt, outcome, pending.read_tool)

    async def _save(
        self, receipt: str, outcome: dict[str, Any], context: ToolContext
    ) -> dict[str, Any]:
        assert self.recovery.database is not None

        outcome = {
            key: context.mask_prepared_secrets(value, include_keys=key == "data")
            for key, value in outcome.items()
        }

        def save(db: Any) -> str:
            db.execute(
                "UPDATE protected_calls SET sealed_outcome=?, sealed_received=NULL, "
                "sealed_literals=NULL WHERE receipt_id=? AND sealed_outcome IS NULL",
                (payload, receipt),
            )
            row = db.execute(
                "SELECT sealed_outcome FROM protected_calls WHERE receipt_id=?", (receipt,)
            ).fetchone()
            return str(row["sealed_outcome"])

        while True:
            try:
                payload = await self.recovery.seal(receipt, "protected_calls.outcome", outcome)
                saved = await self.recovery.database.write_async(save)
                await self.recovery.forget(receipt)
                return await self.recovery.unseal(receipt, "protected_calls.outcome", saved)
            except DatabaseUnavailableError, SecretStoreError, OSError:
                await _sleep(30)

    async def _deliver(self, receipt: str, outcome: dict[str, Any], read_tool: str | None) -> None:
        assert self.host.restore_tool_call is not None
        assert self.host.deliver_tool_outcome is not None
        assert self.recovery.database is not None
        while not self._closed:
            try:
                original = await self.host.restore_tool_call(receipt)
            except DatabaseUnavailableError, OSError:
                await _sleep(30)
                continue
            if original is None:
                await retry_storage(self._forget, receipt)
                return
            data = {
                "tool": original.tool_name,
                "result_id": receipt,
                **outcome_preview(outcome),
            }
            if read_tool == "background_tasks":
                if "preview" in data:
                    data["read"] = {"tool": read_tool, "action": "read", "id": receipt}
            elif read_tool:
                # Match a previously accepted pre-upgrade completion byte for byte.
                data["read"] = {"tool": read_tool, "action": "read", "result_id": receipt}
            quoted = (
                json.dumps(data, ensure_ascii=True).replace("<", "\\u003c").replace(">", "\\u003e")
            )
            message = (
                "MCP background call finished. The original call was not repeated. "
                "Result or error (quoted data): " + quoted
            )
            try:
                delivered = await self.host.deliver_tool_outcome(receipt, message)
            except DatabaseUnavailableError, OSError:
                delivered = False
            if delivered:
                try:
                    await self.recovery.database.write_async(
                        lambda db: db.execute(
                            "UPDATE protected_calls SET delivered=1 WHERE receipt_id=?", (receipt,)
                        )
                    )
                    return
                except DatabaseUnavailableError, OSError:
                    pass  # The host deduplicates a repeated final delivery after an ack failure.
            await _sleep(30)

    async def resume(self, runners: dict[str, ConnectionRunner]) -> None:
        database = self.recovery.database
        if database is None or self._closed:
            return
        rows = await database.read_async(
            lambda db: [
                dict(row)
                for row in db.execute(
                    "SELECT receipt_id, connection_id, configuration_hash, arguments_json, "
                    "sealed_received, sealed_outcome, sealed_literals, delivered "
                    "FROM protected_calls"
                )
            ]
        )
        self.recovery.deferred_receipts.update(row["receipt_id"] for row in rows)
        for row in rows:
            receipt = row["receipt_id"]
            if receipt in self._workers:
                continue
            if row["delivered"]:
                await self.recovery.prune_delivered(receipt, self._forget)
                continue
            self._resumed[receipt] = row["configuration_hash"]
            self._start(
                receipt,
                row["connection_id"],
                self._recover(row, runners.get(row["connection_id"]), runners),
            )

    async def _recover(
        self,
        row: dict[str, Any],
        runner: ConnectionRunner | None,
        runners: dict[str, ConnectionRunner],
    ) -> None:
        assert self.recovery.database is not None
        assert self.host.restore_tool_call is not None
        receipt = row["receipt_id"]
        arguments = recovery_arguments(row["arguments_json"])
        controls = arguments.get("background_tasks") if arguments else None
        read_tool = "background_tasks" if controls else None
        if controls is None:
            read_tool = f"mcp_{row['connection_id']}"
        context = await retry_storage(self.host.restore_tool_call, receipt)
        if context is None:
            await retry_storage(self._forget, receipt)
            return
        context = await retry_storage(
            self.recovery.restore_context,
            receipt,
            "protected_calls",
            context,
            row["sealed_literals"],
        )
        if row["sealed_outcome"] is not None:
            outcome = await retry_storage(
                self.recovery.unseal, receipt, "protected_calls.outcome", row["sealed_outcome"]
            )
        elif row["sealed_received"] is not None:
            outcome = await retry_storage(
                self._present_received,
                row,
                context,
                arguments,
                "protected_calls.received",
                row["sealed_received"],
            )
            outcome = await self._save(receipt, outcome, context)
        else:
            native = await retry_storage(
                self.recovery.database.read_async,
                lambda db: db.execute(
                    "SELECT sealed_task, sealed_outcome FROM protected_tasks WHERE receipt_id=?",
                    (receipt,),
                ).fetchone(),
            )
            if native is not None and native["sealed_outcome"] is not None:
                outcome = await retry_storage(
                    self._present_received,
                    row,
                    context,
                    arguments,
                    "protected_tasks.outcome",
                    native["sealed_outcome"],
                )
            elif (
                native is not None
                and runner is not None
                and arguments is not None
                and runner.config["enabled"]
                and configuration_hash(runner.config) == row["configuration_hash"]
                and (
                    run := await retry_storage(
                        self.recovery.restore_task, receipt, native["sealed_task"]
                    )
                )
                is not None
            ):

                async def recover() -> dict[str, Any]:
                    result = None
                    try:
                        while result is None:
                            if receipt in self._cancellations:
                                raise asyncio.CancelledError
                            result = await self.recovery.read_task(
                                runners, row, run, context, arguments
                            )
                    except asyncio.CancelledError:
                        if receipt in self._cancellations and not self._closed:
                            current = self.recovery.usable(runners, row)
                            if current is None or not await current.cancel_task(run):
                                pending.cancelled = _CANCEL_UNSENT
                        raise
                    return result

                invocation = asyncio.create_task(recover(), name=f"mcp-resumed:{runner.id}")
                persisted = asyncio.Event()
                persisted.set()
                pending = _Pending(runner, context, invocation, persisted, read_tool, run)
                self._pending[receipt] = pending
                await self._complete(receipt, pending, arguments)
                return
            else:
                outcome = unknown_outcome()
            outcome = await self._save(receipt, outcome, context)
        await self._deliver(receipt, outcome, read_tool)

    async def _present_received(
        self,
        row: dict[str, Any],
        context: ToolContext,
        arguments: dict[str, Any] | None,
        field: str,
        sealed: str,
    ) -> dict[str, Any]:
        async def reply() -> dict[str, Any]:
            payload = await self.recovery.unseal(row["receipt_id"], field, sealed)
            # A native reply is saved in its own envelope.
            return payload.get("received", payload) if native else payload

        native = field == "protected_tasks.outcome"
        # A known reply can be rendered without knowing its original Tool name.
        return await self.finish(row["connection_id"], context, arguments or {}, reply())

    async def list_tasks(
        self, context: ToolContext, connection: str, allowed: Collection[str]
    ) -> list[dict[str, Any]]:
        """List only active, readable calls of this Session and connection."""
        candidates = []
        for receipt, owner in tuple(self._connections.items()):
            if owner != connection:
                continue
            document = await self.load_result(receipt, context, connection)
            if not document or document["payload"].get("state") != "running":
                continue
            source = document["source"]
            if not source:
                continue
            candidates.append((remote_tool_name(connection, source), receipt, source))
        return [
            {
                "id": receipt,
                "type": "tool",
                "_source_tool": tool,
                "title": f"{connection} / {source}",
                "status": "cancellation_requested" if receipt in self._cancellations else "running",
            }
            for tool, receipt, source in candidates
            if tool in allowed and context.can_call(tool)
        ]

    async def load_result(
        self, receipt: str, context: ToolContext, connection: str
    ) -> dict[str, Any] | None:
        if self.recovery.database is None or self.host.restore_tool_call is None:
            return None
        original = await self.host.restore_tool_call(receipt)
        if original is None or (
            original.project_id,
            original.agent_id,
            original.session_id,
            original.session_generation_id,
        ) != (
            context.project_id,
            context.agent_id,
            context.session_id,
            context.session_generation_id,
        ):
            return None
        row = await self.recovery.database.read_async(
            lambda db: db.execute(
                "SELECT arguments_json,sealed_outcome FROM protected_calls "
                "WHERE receipt_id=? AND connection_id=?",
                (receipt, connection),
            ).fetchone()
        )
        if row is None:
            return None
        return {
            "connection": connection,
            "source": (recovery_arguments(row["arguments_json"]) or {}).get("name"),
            "payload": await self.recovery.unseal(
                receipt, "protected_calls.outcome", row["sealed_outcome"]
            )
            if row["sealed_outcome"] is not None
            else {
                "state": "running",
                "result_id": receipt,
                "message": "The final result will arrive in this Session. Do not repeat the call.",
            },
        }

    async def cancel(self, receipt: str) -> dict[str, Any]:
        pending = self._pending.get(receipt)
        if (pending is not None and not pending.invocation.done()) or (
            pending is None and receipt in self._workers
        ):
            if receipt not in self._cancellations:
                self._cancellations.add(receipt)
                if pending is not None:
                    if pending.run is not None:
                        # The resumed wait sends the cancellation and reports whether it could.
                        pending.run.kept = True
                    pending.invocation.cancel()
            return tool_success(
                {
                    "state": "cancellation_requested",
                    "result_id": receipt,
                    "message": (
                        "Cancellation was requested. Remote effects may already exist; "
                        "the final outcome will arrive in this Session."
                    ),
                }
            )
        return tool_success(
            {
                "state": "finished",
                "result_id": receipt,
                "read": {"tool": "background_tasks", "action": "read", "id": receipt},
            }
        )

    async def _forget(self, receipt: str) -> None:
        assert self.recovery.database is not None
        await self.recovery.database.write_async(
            lambda db: db.execute("DELETE FROM protected_calls WHERE receipt_id=?", (receipt,))
        )
        self.recovery.deferred_receipts.discard(receipt)
        await self.recovery.forget(receipt)

    async def stop_connection(self, connection: str, config: dict[str, Any] | None = None) -> None:
        """End the waits of a connection that stops; *config* is what it is configured as now.

        A wait resumed after a restart holds a server task handle that stays valid while
        the connection stays enabled and unchanged: it continues on the next runner.
        """
        current = configuration_hash(config) if config is not None and config["enabled"] else None
        for receipt, pending in tuple(self._pending.items()):
            if pending.runner.id != connection:
                continue
            if pending.run is not None:
                if self._resumed.get(receipt) == current:
                    continue
                pending.cancelled = unknown_outcome()
            pending.invocation.cancel()
        # Local result preparation/delivery is independent of the connection. A
        # recovery not yet admitted to a runner observes this flag before resuming.
        for receipt in tuple(self._workers):
            if (
                self._connections.get(receipt) == connection
                and receipt not in self._pending
                and self._resumed.get(receipt) != current
            ):
                self._cancellations.add(receipt)

    async def _save_received(self, receipt: str, payload: dict[str, Any]) -> None:
        assert self.recovery.database is not None
        sealed = await self.recovery.seal(receipt, "protected_calls.received", payload)
        await self.recovery.database.write_async(
            lambda db: db.execute(
                "UPDATE protected_calls SET sealed_received=? "
                "WHERE receipt_id=? AND sealed_outcome IS NULL",
                (sealed, receipt),
            )
        )

    async def _preserve(self, receipt: str, pending: _Pending) -> None:
        """Stop a wait at shutdown, keeping its reply or server task for the next start."""
        # A received reply is already known even if local attachment/result
        # preparation is still awaiting I/O. Preserve it before cancelling that work.
        if (
            pending.invocation.done()
            and not pending.invocation.cancelled()
            and pending.invocation.exception() is None
        ):
            try:
                await self._save_received(receipt, pending.invocation.result())
            except Exception as error:
                # Storage failure must not prevent stopping the live request.
                self.recovery.logger.warning(
                    "MCP received reply could not be saved during shutdown (error_type=%s)",
                    type(error).__name__,
                )
        if pending.run is not None:
            pending.run.kept = True
        pending.runner.preserve_task(pending.context)
        pending.invocation.cancel()

    async def close(self) -> None:
        self._closed = True
        for receipt, pending in tuple(self._pending.items()):
            await self._preserve(receipt, pending)
        invocations = tuple(pending.invocation for pending in self._pending.values())
        tasks = tuple(self._workers.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if invocations:
            await asyncio.gather(*invocations, return_exceptions=True)
