"""Durable server-task waits, resumed without repeating the original Tool call."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import asdict, replace
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from core.database import DatabaseUnavailableError
from core.extensions.databases import Database
from core.extensions.operations import ExtensionHost
from core.secrets.store import SecretStoreUnavailableError
from core.tools.tools import ToolContext, tool_failure

from ._recovery_storage import MIGRATIONS, TASK_SCHEMA, payload_identity, protect_prior_records
from .content import ContentStore, outcome_preview

if TYPE_CHECKING:
    from ._invocation import RetainedCall
    from ._tasks import TaskRun
    from .client import ConnectionRunner

# Renders one MCP outcome as the Tool Result an uninterrupted call returns. A
# connection id instead of its runner stands for an already received payload.
Finish = Callable[
    ["ConnectionRunner | str", ToolContext, dict[str, Any], Awaitable[dict[str, Any]]],
    Awaitable[dict[str, Any]],
]
_sleep = asyncio.sleep
_RETRY_SECONDS = 30.0
_TRANSIENT_STORAGE = (DatabaseUnavailableError, SecretStoreUnavailableError, OSError)


async def retry_storage[T, **P](
    operation: Callable[P, Awaitable[T]], *args: P.args, **kwargs: P.kwargs
) -> T:
    """Retry one local recovery step, retaining any already received reply."""
    while True:
        try:
            return await operation(*args, **kwargs)
        except _TRANSIENT_STORAGE:
            await _sleep(_RETRY_SECONDS)


def recovery_arguments(raw: str) -> dict[str, Any] | None:
    try:
        value = json.loads(raw)
    except ValueError, TypeError, RecursionError:
        return None
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("name"), str)
        or not value["name"].strip()
    ):
        return None
    return value


def unknown_outcome(
    reason: str = "the MCP wait was interrupted before a result was saved",
) -> dict[str, Any]:
    return tool_failure(
        "mcp_call_unconfirmed",
        f"The call's outcome is unknown: {reason}. It was not repeated. "
        "Check the target's state before deciding whether to call it again.",
    )


def configuration_hash(config: dict[str, Any]) -> str:
    selection = {
        key: value
        for key, value in config.items()
        if key not in {"description", "enabled", "timeout"}
    }
    return hashlib.sha256(json.dumps(selection, sort_keys=True).encode()).hexdigest()


class TaskRecovery:
    def __init__(
        self,
        host: ExtensionHost,
        logger: Any,
        *,
        content: ContentStore | None = None,
        finish: Finish | None = None,
    ) -> None:
        self.host = host
        self._finish = finish
        # Per connection, what ends the pause of its waits before the next attempt.
        self._wakes: dict[str, asyncio.Event] = {}
        self.logger = logger
        self.database: Database | None = None
        self.content = content if content is not None else ContentStore(host)
        self._acknowledgments: set[asyncio.Task[None]] = set()
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._runs: dict[str, TaskRun] = {}
        self._connections: dict[str, str] = {}
        # Calls captured in this process retain their ordinary delivery owner,
        # including reconnects and the gap before canonical result persistence.
        self._live_receipts: set[str] = set()
        self.deferred_receipts: set[str] = set()
        self._retired: weakref.WeakSet[ConnectionRunner] = weakref.WeakSet()
        self._capturing = asyncio.Lock()
        self._closed = False

    async def open(self) -> None:
        if self.host.open_database is not None and self.host.capture_tool_call is not None:
            if self.host.protected_data is None:
                raise RuntimeError("MCP recovery requires protected Extension storage.")
            database = await self.host.open_database("tasks", TASK_SCHEMA, migrations=MIGRATIONS)
            await protect_prior_records(database, self.host.protected_data)
            self.database = database

    async def seal(self, receipt: str, field: str, value: dict[str, Any]) -> str:
        assert self.database is not None and self.host.protected_data is not None
        protection = self.host.protected_data
        return await self.database.run_async(
            lambda: protection.seal(payload_identity(receipt, field), json.dumps(value).encode())
        )

    async def unseal(self, receipt: str, field: str, value: str) -> dict[str, Any]:
        assert self.database is not None and self.host.protected_data is not None
        protection = self.host.protected_data
        return await self.database.run_async(
            lambda: json.loads(protection.open(payload_identity(receipt, field), value))
        )

    async def seal_literals(self, receipt: str, owner: str, context: ToolContext) -> str | None:
        literals = context.prepared_secret_literals
        return await self.seal(receipt, f"{owner}.literals", literals) if literals else None

    async def restore_context(
        self, receipt: str, owner: str, context: ToolContext, sealed: str | None
    ) -> ToolContext:
        if sealed is None:
            return context
        literals = await self.unseal(receipt, f"{owner}.literals", sealed)
        return replace(context, prepared_secret_literals=literals)

    async def restore_task(self, receipt: str, sealed: str | None) -> TaskRun | None:
        try:
            if sealed is None:
                raise ValueError("missing native Task handle")
            value = await self.unseal(receipt, "protected_tasks.task", sealed)
            run = _decode(value, receipt)
            if not isinstance(run.state.task_id, str) or not run.state.task_id.strip():
                raise ValueError("missing native Task id")
            return run
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as error:
            self.logger.warning(
                "Invalid saved MCP Task handle (error_type=%s)", type(error).__name__
            )
            return None

    async def remember(
        self,
        runner: ConnectionRunner,
        context: ToolContext | None,
        arguments: dict[str, Any],
        run: TaskRun,
        *,
        retained: RetainedCall | None = None,
    ) -> None:
        database = self.database
        if database is None or context is None or run.receipt_id is not None:
            return
        assert self.host.capture_tool_call is not None
        # A native Task can arrive after the initial Run ended. Its pending
        # Tool Result already owns a receipt, and the host cannot issue another.
        receipt = retained.receipt_id if retained is not None else None
        if receipt is None:
            receipt = await self.host.capture_tool_call(context)
            if receipt is None and retained is not None:
                # Handoff can also finish while capture waits for the host.
                receipt = retained.receipt_id
        if receipt is None:
            return
        async with self._capturing:
            if self._closed or runner in self._retired:
                return
            run.receipt_id = receipt
            self._live_receipts.add(receipt)
            payload = await self.seal(receipt, "protected_tasks.task", _encode(run))
            literals = await self.seal_literals(receipt, "protected_tasks", context)
            await database.write_async(
                lambda connection: connection.execute(
                    "INSERT INTO protected_tasks(receipt_id,connection_id,configuration_hash,"
                    "sealed_task,arguments_json,sealed_literals) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(receipt_id) DO NOTHING",
                    (
                        receipt,
                        runner.id,
                        configuration_hash(runner.config),
                        payload,
                        json.dumps(
                            {
                                "name": arguments["name"],
                                "background_tasks": context.can_call("background_tasks"),
                            }
                        ),
                        literals,
                    ),
                )
            )
            if context.result_persisted_hook is not None and receipt not in self.deferred_receipts:
                context.after_result_persisted(lambda: self._acknowledge(receipt))

    async def checkpoint(self, run: TaskRun) -> None:
        if run.receipt_id is None:
            return
        if run.recovering:
            await retry_storage(self._save_task, run.receipt_id, run)
        else:
            await self._save_task(run.receipt_id, run)

    async def _save_task(self, receipt: str, run: TaskRun) -> None:
        if self.database is not None:
            payload = await self.seal(receipt, "protected_tasks.task", _encode(run))
            await self.database.write_async(
                lambda connection: connection.execute(
                    "UPDATE protected_tasks SET sealed_task=? WHERE receipt_id=?",
                    (payload, receipt),
                )
            )

    async def finish(self, run: TaskRun, payload: dict[str, Any]) -> None:
        """Save the server's reply before anything local can lose it."""
        outcome = {"received": payload}
        if self.database is not None and run.receipt_id is not None:
            if run.receipt_id in self._workers or run.receipt_id in self.deferred_receipts:
                await retry_storage(self._save_outcome, run.receipt_id, outcome)
            else:
                await self._save_outcome(run.receipt_id, outcome)

    async def _save_outcome(self, receipt: str, outcome: dict[str, Any]) -> None:
        assert self.database is not None
        payload = await self.seal(receipt, "protected_tasks.outcome", outcome)
        await self.database.write_async(
            lambda connection: connection.execute(
                "UPDATE protected_tasks SET sealed_outcome=? WHERE receipt_id=?",
                (payload, receipt),
            )
        )

    async def forget(self, receipt: str) -> None:
        if self.database is not None:
            await self.database.write_async(
                lambda connection: connection.execute(
                    "DELETE FROM protected_tasks WHERE receipt_id=?",
                    (receipt,),
                )
            )
        self._live_receipts.discard(receipt)

    async def prune_delivered(self, receipt: str, forget: Callable[[str], Awaitable[None]]) -> None:
        try:
            if (
                self.host.restore_tool_call is not None
                and await self.host.restore_tool_call(receipt) is None
            ):
                await forget(receipt)
        except Exception as error:
            # Its result is already delivered. Leave pruning to a later scan and
            # admit the still-undelivered receipts in this scan immediately.
            self.logger.warning(
                "MCP delivered receipt cleanup deferred (error_type=%s)", type(error).__name__
            )

    def _acknowledge(self, receipt: str) -> None:
        if not self._closed and receipt not in self.deferred_receipts:
            task = asyncio.create_task(self.forget(receipt), name="mcp-task-acknowledge")
            self._acknowledgments.add(task)
            task.add_done_callback(self._acknowledgments.discard)
            task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            self.logger.error("MCP task recovery failed (error_type=%s)", type(error).__name__)

    async def resume(self, runners: dict[str, ConnectionRunner]) -> None:
        if self.database is None or self._closed:
            return
        selected = dict(runners)
        rows = await self.database.read_async(
            lambda connection: [
                dict(row)
                for row in connection.execute(
                    "SELECT receipt_id,connection_id,configuration_hash,sealed_task,"
                    "arguments_json,sealed_outcome,sealed_literals,delivered FROM protected_tasks"
                )
            ]
        )
        for row in rows:
            if self._closed:
                return
            receipt = row["receipt_id"]
            if (
                receipt in self._workers
                or receipt in self._live_receipts
                or receipt in self.deferred_receipts
            ):
                continue
            if row["delivered"]:
                await self.prune_delivered(receipt, self.forget)
                continue
            runner = selected.get(row["connection_id"])
            if (
                runner is None
                or runners.get(row["connection_id"]) is not runner
                or runner in self._retired
                or not runner.config["enabled"]
                or configuration_hash(runner.config) != row["configuration_hash"]
            ):
                continue
            task = asyncio.create_task(
                self._recover(runner, row, runners), name=f"mcp-task-recovery:{runner.id}"
            )
            self._workers[receipt] = task
            self._connections[receipt] = runner.id
            task.add_done_callback(partial(self._worker_finished, receipt))
            task.add_done_callback(self._finished)

    def _worker_finished(self, receipt: str, task: asyncio.Task[None]) -> None:
        if self._workers.get(receipt) is task:
            self._workers.pop(receipt)
            self._connections.pop(receipt, None)

    def usable(
        self, runners: dict[str, ConnectionRunner], row: dict[str, Any]
    ) -> ConnectionRunner | None:
        """The current runner of *row*'s connection, if it may serve that saved call.

        A connection the user disconnected stays down until something else connects it.
        """
        runner = runners.get(row["connection_id"])
        if (
            runner is None
            or runner in self._retired
            or not runner.config["enabled"]
            or configuration_hash(runner.config) != row["configuration_hash"]
            or runner.state == "disconnected"
        ):
            return None
        return runner

    async def read_task(
        self,
        runners: dict[str, ConnectionRunner],
        row: dict[str, Any],
        run: TaskRun,
        context: ToolContext,
        arguments: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Try once to read the saved server task of *row*, never sending its Tool call again.

        ``None`` means it could not be read yet; the pause before the next attempt
        is over then. Each attempt uses the connection's current runner, so the wait
        outlives a reconnect. An error is final.
        """
        from ._calls import TaskInterruptedError

        runner = self.usable(runners, row)
        if runner is not None:
            try:
                return await runner.recover_task(run, context, {"name": arguments["name"]})
            except TaskInterruptedError:
                pass
        wake = self._wakes.setdefault(row["connection_id"], asyncio.Event())
        pause = {
            asyncio.ensure_future(_sleep(_RETRY_SECONDS)),
            asyncio.ensure_future(wake.wait()),
        }
        try:
            await asyncio.wait(pause, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiting in pause:
                waiting.cancel()
        return None

    def wake(self, connection_id: str) -> None:
        """Let the waits of a connection that came up try again at once."""
        wake = self._wakes.pop(connection_id, None)
        if wake is not None:
            wake.set()

    async def _recover(
        self,
        runner: ConnectionRunner,
        row: dict[str, Any],
        runners: dict[str, ConnectionRunner],
    ) -> None:
        assert self.host.restore_tool_call is not None
        assert self.host.deliver_tool_outcome is not None
        assert self._finish is not None
        receipt = row["receipt_id"]
        run: TaskRun | None = None
        saved = None
        received = None
        outcome = None
        prepared = False
        arguments = recovery_arguments(row["arguments_json"])
        if row["sealed_outcome"] is not None:
            saved = await retry_storage(
                self.unseal, receipt, "protected_tasks.outcome", row["sealed_outcome"]
            )
            received = saved.get("received")
        elif arguments is None:
            outcome = unknown_outcome()
        else:
            run = await retry_storage(self.restore_task, receipt, row["sealed_task"])
            if run is None:
                outcome = unknown_outcome()
            else:
                self._runs[receipt] = run
        try:
            while not self._closed:
                context = await retry_storage(self.host.restore_tool_call, receipt)
                if context is None:
                    await retry_storage(self.forget, receipt)
                    return
                context = await retry_storage(
                    self.restore_context,
                    receipt,
                    "protected_tasks",
                    context,
                    row["sealed_literals"],
                )
                if not prepared:
                    if outcome is None and saved is None and received is None:
                        assert run is not None and arguments is not None
                        reading = asyncio.ensure_future(
                            self.read_task(runners, row, run, context, arguments)
                        )
                        try:
                            received = await reading
                        except ValueError:
                            outcome = await retry_storage(
                                self._finish,
                                runner,
                                context,
                                arguments,
                                # Failed: it only carries the error.
                                cast("asyncio.Future[dict[str, Any]]", reading),
                            )
                        else:
                            if received is None:
                                continue
                    if received is not None:
                        outcome = await retry_storage(
                            self._present_received, runner.id, context, arguments, received
                        )
                    if outcome is not None:
                        outcome = await retry_storage(self.content.protect, outcome, context)
                    else:
                        # An earlier version saved this as its outcome. The Note can already
                        # be in the history, so its form must not change.
                        assert saved is not None
                        earlier, _artifacts = await retry_storage(
                            self.content.preserve, saved, context=context
                        )
                        outcome = earlier
                    await retry_storage(self._save_outcome, receipt, outcome)
                    prepared = True
                assert outcome is not None
                text = _outcome_note(
                    context.tool_name,
                    runner.id,
                    receipt,
                    outcome,
                    (arguments or {}).get("background_tasks"),
                )
                assert self.database is not None
                try:
                    if await self.host.deliver_tool_outcome(receipt, text):
                        await self.database.write_async(
                            lambda connection: connection.execute(
                                "UPDATE protected_tasks SET delivered=1, sealed_task=NULL, "
                                "sealed_literals=NULL WHERE receipt_id=?",
                                (receipt,),
                            )
                        )
                        return
                except _TRANSIENT_STORAGE:
                    # The host deduplicates a repeated delivery of the saved result.
                    pass
                await _sleep(_RETRY_SECONDS)
        finally:
            self._runs.pop(receipt, None)

    async def _present_received(
        self,
        connection_id: str,
        context: ToolContext,
        arguments: dict[str, Any] | None,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        async def reply() -> dict[str, Any]:
            return payload

        assert self._finish is not None
        return await self._finish(connection_id, context, arguments or {}, reply())

    async def load_result(
        self, receipt: str, context: ToolContext, connection_id: str
    ) -> dict[str, Any] | None:
        if self.database is None or self.host.restore_tool_call is None:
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
        row = await self.database.read_async(
            lambda connection: connection.execute(
                "SELECT sealed_outcome,arguments_json FROM protected_tasks WHERE receipt_id=? AND "
                "connection_id=? AND delivered=1",
                (receipt, connection_id),
            ).fetchone()
        )
        if row is None:
            return None
        return {
            "connection": connection_id,
            "source": (recovery_arguments(row["arguments_json"]) or {}).get("name"),
            "payload": await self.unseal(receipt, "protected_tasks.outcome", row["sealed_outcome"]),
        }

    async def stop_connection(
        self,
        connection_id: str,
        *,
        runner: ConnectionRunner | None = None,
        remove: bool = False,
    ) -> None:
        # Fence late captures before stopping the connection; a reused id belongs
        # to a different runner and must never revive the retired invocation.
        async with self._capturing:
            if runner is not None:
                self._retired.add(runner)
        # The waits of a connection that stays configured continue on its next runner.
        workers = [
            task
            for receipt, task in self._workers.items()
            if remove and self._connections.get(receipt) == connection_id
        ]
        for task in workers:
            task.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        if remove and self.database is not None:
            await self.database.write_async(
                lambda connection: connection.execute(
                    "DELETE FROM protected_tasks WHERE connection_id=?",
                    (connection_id,),
                )
            )

    async def close(self) -> None:
        self._closed = True
        for run in self._runs.values():
            run.kept = True
        workers = tuple(self._workers.values())
        for task in workers:
            task.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        if self._acknowledgments:
            await asyncio.gather(*tuple(self._acknowledgments), return_exceptions=True)


def _encode(run: TaskRun) -> dict[str, Any]:
    return {
        "state": asdict(run.state),
        "legacy": run.legacy,
        "received_at": run.received_at,
        "answers": {
            key: value.model_dump(mode="json", by_alias=True, exclude_none=True)
            for key, value in run.answers.items()
        },
    }


def _decode(value: dict[str, Any], receipt: str) -> TaskRun:
    from ._tasks import _INPUT_RESPONSE, TaskRun, TaskState

    age = max(0.0, time.time() - value["received_at"])
    return TaskRun(
        TaskState(**value["state"]),
        legacy=value["legacy"],
        seen=time.monotonic() - age,
        received_at=value["received_at"],
        receipt_id=receipt,
        answers={
            key: _INPUT_RESPONSE.validate_python(item, by_name=False)
            for key, item in value["answers"].items()
        },
    )


def _outcome_note(
    tool_name: str,
    connection: str,
    receipt: str,
    outcome: dict[str, Any],
    background_tasks: bool | None,
) -> str:
    # The server's content is data, including any reminder-like tags it contains.
    value = {"tool": tool_name, **outcome_preview(outcome)}
    if "preview" in value and background_tasks:
        value["read"] = {"tool": "background_tasks", "action": "read", "id": receipt}
    elif "preview" in value and background_tasks is None:
        # A pre-upgrade Note might already be in history. Its receipt requires
        # a byte-identical retry even if the database acknowledgement was lost.
        value["read"] = {"tool": f"mcp_{connection}", "action": "read", "result_id": receipt}
    quoted = json.dumps(value, ensure_ascii=True).replace("<", "\\u003c").replace(">", "\\u003e")
    return (
        "MCP task recovery after its Run stopped. The original call was not repeated. "
        "Result or recovery error (quoted data): " + quoted
    )
