"""Tool batch scheduling, concurrency barriers, and per-call cancellation hooks."""

from __future__ import annotations

import asyncio
import contextvars
import weakref
from collections.abc import Awaitable, Callable, Sequence
from functools import partial
from typing import TYPE_CHECKING

from core.computers import normalize_execution
from core.tools._tool_context import (
    ToolCall,
    ToolCancelCallback,
    ToolCancelCheckHook,
    ToolCancelRegistrationHook,
    ToolContext,
    ToolEarlierCallsHook,
    ToolExecutionConfig,
    ToolResultPersistedCallback,
    ToolResultPersistedHook,
)
from core.tools._tool_results import (
    tool_failure_for_exception,
)
from core.tools.contracts import JsonObject
from core.utils.workers import cancel_and_wait

if TYPE_CHECKING:
    from core.tools.tools import ToolRegistry

DEFAULT_TOOL_CONCURRENCY_LIMIT = 500


class _BatchSlot:
    """Let a sibling in this batch run while a Tool waits for a decision or another call."""

    def __init__(self, semaphore: asyncio.Semaphore) -> None:
        self._semaphore = semaphore
        self._held = False
        self._closed = False
        self._waiters = 0
        self._resuming: asyncio.Task[None] | None = None

    async def __aenter__(self) -> _BatchSlot:
        await self._acquire()
        return self

    async def _acquire(self) -> None:
        await self._semaphore.acquire()
        self._held = True

    async def __aexit__(self, *args: object) -> None:
        self._closed = True
        try:
            if self._resuming is not None:
                await cancel_and_wait(self._resuming)
        finally:
            self._release()

    def _release(self) -> None:
        if self._held:
            self._semaphore.release()
            self._held = False

    async def wait[T](self, pending: Awaitable[T]) -> T:
        # A background shell process can request or finish an approval after
        # its Tool returned. Only the live Tool occupies execution slots.
        if self._closed:
            return await pending
        if self._waiters == 0:
            self._release()
        self._waiters += 1
        try:
            result = await pending
            if not self._closed:
                # Concurrent decisions for one call share one reacquisition.
                if self._resuming is None and not self._held:
                    self._resuming = asyncio.create_task(self._acquire())
                if restoring := self._resuming:
                    await asyncio.wait((restoring,))
                    if not restoring.cancelled():
                        restoring.result()
            return result
        finally:
            self._waiters -= 1
            if self._waiters == 0 and self._resuming is not None:
                restoring = self._resuming
                self._resuming = None
                if not restoring.done():
                    await cancel_and_wait(restoring)


class ToolExecutor:
    """Schedule concurrent Tool groups around explicit serial barriers."""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        per_run_limit: int = DEFAULT_TOOL_CONCURRENCY_LIMIT,
    ) -> None:
        if per_run_limit < 1:
            raise ValueError("Per-run tool concurrency limit must be at least 1")

        self._registry = registry
        self._per_run_limit = per_run_limit

    async def execute_many(
        self,
        tool_calls: Sequence[ToolCall],
        config: ToolExecutionConfig,
    ) -> list[JsonObject]:
        """Execute parallel-by-default calls and return results in request order."""
        batch = self.start_batch(config)
        for tool_call in tool_calls:
            batch.add(tool_call)
        return await batch.results()

    def start_batch(
        self,
        config: ToolExecutionConfig,
        *,
        context: contextvars.Context | None = None,
    ) -> ToolBatch:
        """Open a batch that starts each call as soon as it is added.

        ``context`` is the ``contextvars`` state the calls run in (a copy per
        call); by default each call copies the context of the caller of ``add``.
        """
        return ToolBatch(self, config, context=context)

    async def _execute_one(
        self,
        tool_call: ToolCall,
        index: int,
        config: ToolExecutionConfig,
        per_run_semaphore: asyncio.Semaphore,
        earlier_calls_hook: ToolEarlierCallsHook,
    ) -> JsonObject:
        async with _BatchSlot(per_run_semaphore) as slot:
            # Per-call cancel hooks close over tool_call.id so concurrent sibling
            # tool calls in one execution group each register/inspect their own id.
            cancel_registration_hook, cancel_check_hook = _build_per_call_cancel_hooks(
                config, tool_call.id
            )
            result_persisted_hook: ToolResultPersistedHook | None = None
            result_persisted_registrar = config.tool_call_result_persisted_registrar
            if result_persisted_registrar is not None:

                def register_result_persisted(callback: ToolResultPersistedCallback) -> None:
                    result_persisted_registrar(tool_call.id, callback)

                result_persisted_hook = register_result_persisted
            context = ToolContext(
                agent_id=config.agent_id,
                session_id=config.session_id,
                session_generation_id=config.session_generation_id,
                run_id=config.run_id,
                tool_call_id=tool_call.id,
                tool_name=tool_call.name,
                tool_call_index=index,
                workspace=config.workspace,
                vbot_root=config.vbot_root,
                data_root=config.data_root,
                iteration_number=config.iteration_number,
                agent_model=config.agent_model,
                agent_thinking_effort=config.agent_thinking_effort,
                execution_owner=config.execution_owner,
                cwd=config.cwd,
                ssh_directory=config.ssh_directory,
                project_id=config.project_id,
                skill_project_id=config.skill_project_id,
                working_project_id=config.working_project_id,
                memory_prompt_mode=config.memory_prompt_mode,
                project_memory_enabled=config.project_memory_enabled,
                skill_agent_id=config.skill_agent_id,
                run_kind=config.run_kind,
                direct_user_input=config.direct_user_input,
                subagent_session=config.subagent_session,
                programmatic=config.programmatic,
                parent_tool_name=config.parent_tool_name,
                tool_call_hook=config.tool_call_hook,
                permissions=config.permissions,
                approval_hook=config.approval_hook,
                approval_refresh_hook=config.approval_refresh_hook,
                approval_wait_hook=slot.wait,
                execution=normalize_execution(config.execution),
                reply_surface=config.reply_surface,
                emit_hook=config.emit_hook,
                cancellation_hook=config.cancellation_hook,
                cancel_registration_hook=cancel_registration_hook,
                cancel_check_hook=cancel_check_hook,
                _earlier_calls_hook=earlier_calls_hook,
                note_hook=config.note_hook,
                skill_activation_hook=(
                    partial(config.skill_activation_hook, tool_call.id)
                    if config.skill_activation_hook is not None
                    else None
                ),
                result_persisted_hook=result_persisted_hook,
                delivery_receipt_hook=config.tool_delivery_receipt_registrar,
                request_turn_end_hook=config.tool_turn_end_registrar,
                result_payload_hook=config.tool_result_payload_registrar,
                allowed_skills=config.allowed_skills,
                skill_ceiling=config.skill_ceiling,
                temporary_agent=config.temporary_agent,
                skill_env_keys=config.skill_env_keys,
                tool_settings=config.tool_settings,
                delegation_bindings=config.delegation_bindings,
                _scoped_delegation_bindings=config.scoped_delegation_bindings,
                session_tool_grants=config.session_tool_grants,
                input_contract=config.input_contracts.get(tool_call.name),
                # On-demand Tools have contracts before the Model was shown them.
                offered_tools=(
                    frozenset(config.input_contracts).difference(config.loadable_tools)
                    if config.input_contracts
                    else None
                ),
                loadable_tools=config.loadable_tools,
                unloadable_tools=frozenset(config.unloadable_tools),
                tool_load_hook=config.tool_load_registrar,
                worked_paths_hook=config.worked_paths_registrar,
                change_tracker=config.change_tracker,
                _received_results_hook=config.received_results_hook,
            )
            return await self._dispatch_with_envelope(context, tool_call, config.allowed_tools)

    async def _dispatch_with_envelope(
        self,
        context: ToolContext,
        tool_call: ToolCall,
        allowed_tools: Sequence[str] | None,
    ) -> JsonObject:
        try:
            return await self._registry.dispatch(context, tool_call.arguments, allowed_tools)
        except Exception as error:
            return tool_failure_for_exception(
                context.tool_name, error, model_name=context.model_tool_name()
            )


def _after_all(tasks: Sequence[asyncio.Task[JsonObject]]) -> asyncio.Future[None] | None:
    """Share one completion signal across all followers of a group."""
    remaining = len(tasks)
    if not remaining:
        return None
    ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    def settled(task: asyncio.Future[JsonObject]) -> None:
        nonlocal remaining
        # An ordinary Tool failure returns an envelope. Only an aborted
        # task stops the group, with the original error owned by results().
        if task.cancelled() or task.exception() is not None:
            ready.cancel()
        remaining -= 1
        if not remaining and not ready.cancelled():
            ready.set_result(None)

    for task in tasks:
        task.add_done_callback(settled)
    return ready


class ToolBatch:
    """One turn's Tool Calls, each started as soon as it is added.

    Consecutive file changes can overlap each other and earlier parallel
    work. Later calls wait for the changes. Serial Tools wait for all prior
    work and block all later calls. Results keep the order of addition.
    """

    def __init__(
        self,
        executor: ToolExecutor,
        config: ToolExecutionConfig,
        *,
        context: contextvars.Context | None,
    ) -> None:
        self._executor = executor
        self._config = config
        self._context = context
        self._per_run_semaphore = asyncio.Semaphore(executor._per_run_limit)
        self._tasks: list[asyncio.Task[JsonObject]] = []
        self._calls: list[ToolCall] = []
        # Serial calls wait for the entire group. Parallel calls wait only
        # for the latest serial call or the last closed group of file changes.
        self._group: list[asyncio.Task[JsonObject]] = []
        self._barrier: asyncio.Future[None] | None = None
        self._changes: list[asyncio.Task[JsonObject]] = []

    def __len__(self) -> int:
        return len(self._tasks)

    def add(self, tool_call: ToolCall) -> None:
        """Start one call at the next position, after the calls it must follow."""
        index = len(self._tasks)
        policy = self._executor._registry.scheduling_policy(tool_call.name, tool_call.arguments)
        if policy == "serial":
            self._barrier = _after_all(self._group)
            self._group = []
            self._changes = []
        elif policy == "parallel" and self._changes:
            self._barrier = _after_all(self._changes)
            self._changes = []
        task = asyncio.create_task(
            self._run(tool_call, index, self._barrier),
            name=f"tool:{tool_call.name}:{tool_call.id}",
            context=self._context.copy() if self._context is not None else None,
        )
        self._tasks.append(task)
        self._calls.append(tool_call)
        self._group.append(task)
        if policy == "serial":
            self._barrier = _after_all([task])
        elif policy == "file_change" and not self._config.programmatic:
            # Python threads control their own dependencies, unlike calls
            # emitted together in a Model response.
            self._changes.append(task)

    async def results(self) -> list[JsonObject]:
        """Wait for every added call and return the results in call order."""
        try:
            return list(await asyncio.gather(*self._tasks))
        except BaseException:
            # A child failure does not make gather cancel its siblings. Keep
            # ownership until their cancellation cleanup has settled, then
            # preserve the original abort for the Run boundary.
            await self.aclose()
            raise

    async def result(self, index: int) -> JsonObject:
        """Wait for one added call while preserving the batch's scheduling barriers."""
        return await self._tasks[index]

    async def aclose(self) -> None:
        """Cancel every call that has not finished and wait until all settled."""
        for task in self._tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def settle(self) -> list[JsonObject | None]:
        """Cancel the unfinished calls; return each finished call's result in call order.

        A call that was cancelled or raised has no result and yields ``None``.
        """
        await self.aclose()
        return [
            task.result() if not task.cancelled() and task.exception() is None else None
            for task in self._tasks
        ]

    async def _run(
        self,
        tool_call: ToolCall,
        index: int,
        barrier: asyncio.Future[None] | None,
    ) -> JsonObject:
        if barrier is not None:
            # Cancelling one waiter must not release or cancel its siblings.
            await asyncio.shield(barrier)
        # A finished call's context can outlive it in a reference cycle; it must
        # not keep the batch's results alive. A running call holds its batch.
        batch_ref = weakref.ref(self)

        def earlier_calls(tool_name: str) -> Callable[[], Awaitable[object]] | None:
            batch = batch_ref()
            return None if batch is None else batch._earlier_calls(index, tool_name)

        return await self._executor._execute_one(
            tool_call,
            index,
            self._config,
            self._per_run_semaphore,
            self._config.earlier_calls_hook or earlier_calls,
        )

    def _earlier_calls(self, index: int, tool_name: str) -> Callable[[], Awaitable[object]] | None:
        """Return how to wait for the unfinished *tool_name* calls before position *index*.

        A call never waits for a later one, so calls cannot wait for each other.
        """
        registry = self._executor._registry
        unfinished = [
            task
            for task, call in zip(self._tasks[:index], self._calls[:index], strict=True)
            if not task.done() and registry.target_name(call.name, call.arguments) == tool_name
        ]
        # Ending asyncio.wait early, unlike gather, leaves the other calls running.
        return partial(asyncio.wait, unfinished) if unfinished else None


def _build_per_call_cancel_hooks(
    config: ToolExecutionConfig, tool_call_id: str
) -> tuple[ToolCancelRegistrationHook | None, ToolCancelCheckHook | None]:
    """Return per-call cancel hooks that close over *tool_call_id*.

    When the config carries a registrar/check that takes a tool call id, this
    binds the per-call id so concurrent sibling tool calls each see their own
    registry entry. Falls back to the group-wide hooks when the per-call fields
    are absent (e.g., executor tests that wire hooks directly).
    """
    registration_hook: ToolCancelRegistrationHook | None
    if config.tool_call_cancel_registrar is not None:
        registrar = config.tool_call_cancel_registrar

        def registration_hook(callback: ToolCancelCallback) -> None:
            registrar(tool_call_id, callback)

    else:
        registration_hook = config.cancel_registration_hook

    check_hook: ToolCancelCheckHook | None
    if config.tool_call_cancel_check is not None:
        check = config.tool_call_cancel_check

        def check_hook() -> bool:
            return check(tool_call_id)

    else:
        check_hook = config.cancel_check_hook

    return registration_hook, check_hook
