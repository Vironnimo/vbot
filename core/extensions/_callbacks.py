"""Bounded callback execution, lifecycle deadlines and slow-handler diagnostics."""

from __future__ import annotations

import asyncio
import inspect
import time
import weakref
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any

from core.extensions._callback_tasks import ExtensionTaskExitError, extension_task_context
from core.extensions._declarations import (
    Deny,
    ExtensionUnavailableError,
    HookContext,
    HookHandler,
    LifecycleHandler,
)
from core.utils._daemon_executor import DaemonExecutor
from core.utils.logging import get_logger
from core.utils.workers import BoundedWorkerPool, cancel_and_wait, settle_before_cancelling

_LOGGER = get_logger("extensions")
_EXTENSION_WORKER_LIMIT = 8
_OWNER_WORKER_LIMIT = _EXTENSION_WORKER_LIMIT // 2
_SLOW_EXTENSION_HANDLER_SECONDS = 1.0
# Startup, shutdown and quiesce each get this long before their caller moves on.
_LIFECYCLE_HANDLER_TIMEOUT_SECONDS = 30.0
# Observers and transformations run on the critical path of every participating Run.
_HOOK_HANDLER_TIMEOUT_SECONDS = 30.0
_EXTENSION_WORKERS = BoundedWorkerPool(
    name="extension",
    max_workers=_EXTENSION_WORKER_LIMIT,
    executor=DaemonExecutor(_EXTENSION_WORKER_LIMIT, name="extension", inherit_context=True),
)
_detached_tasks: set[asyncio.Task[Any]] = set()
_wait = asyncio.wait


@dataclass
class _OwnerCallbacks:
    workers: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(_OWNER_WORKER_LIMIT)
    )
    users: int = 0
    detached: set[asyncio.Future[Any]] = field(default_factory=set)


_owner_callbacks: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, weakref.WeakValueDictionary[str, _OwnerCallbacks]
] = weakref.WeakKeyDictionary()


def _owner_state(extension_name: str) -> _OwnerCallbacks:
    owners = _owner_callbacks.setdefault(asyncio.get_running_loop(), weakref.WeakValueDictionary())
    return owners.setdefault(extension_name, _OwnerCallbacks())


def _forget_owner(extension_name: str, state: _OwnerCallbacks) -> None:
    if not state.users and not state.detached:
        _owner_callbacks[asyncio.get_running_loop()].pop(extension_name, None)


class ExtensionCallbackBusyError(ExtensionUnavailableError):
    """A previous callback has yet to release this owner's admission."""


def _check_owner_available(state: _OwnerCallbacks) -> None:
    if any(not task.done() for task in state.detached):
        raise ExtensionCallbackBusyError("An earlier Extension callback is still running")


class ExtensionHandlerTimeoutError(TimeoutError):
    """Raised when a caller stops waiting for an Extension callback at its deadline."""

    def __init__(self, timeout_seconds: float) -> None:
        super().__init__(f"timed out after {timeout_seconds:g} seconds")


async def invoke_extension_handler(
    handler: Callable[..., Any], *arguments: Any, extension_name: str, **keyword_arguments: Any
) -> Any:
    """Invoke a required callback, keeping real caller cancellation and settlement together."""
    return await invoke_isolated_handler(
        partial(handler, *arguments, **keyword_arguments),
        extension_name=extension_name,
        description="callback",
        settle_on_cancel=True,
    )


async def _run_extension_handler(
    handler: Callable[..., Any],
    *arguments: Any,
    extension_name: str,
    settle_on_cancel: bool,
    **keyword_arguments: Any,
) -> Any:
    """Invoke one sync or async Extension callback without loop-blocking sync work."""
    state = _owner_state(extension_name)
    state.users += 1
    try:
        _check_owner_available(state)
        with extension_task_context(extension_name):
            if inspect.iscoroutinefunction(handler):
                result = handler(*arguments, **keyword_arguments)
            else:

                async def require_owner_available() -> None:
                    _check_owner_available(state)

                def invoke_sync() -> Any:
                    try:
                        with extension_task_context(extension_name):
                            return handler(*arguments, **keyword_arguments)
                    except SystemExit as exc:
                        raise ExtensionTaskExitError(
                            "Extension callback called sys.exit()"
                        ) from exc

                # One owner cannot occupy the whole shared pool. Keep its permit
                # until an admitted worker really settles, including cancellation.
                await state.workers.acquire()
                try:
                    _check_owner_available(state)
                    worker = await _EXTENSION_WORKERS.submit_guarded(
                        require_owner_available, invoke_sync
                    )
                except BaseException:
                    state.workers.release()
                    raise
                worker.add_done_callback(lambda _: state.workers.release())
                if settle_on_cancel:
                    try:
                        result = await settle_before_cancelling(worker)
                    except asyncio.CancelledError:
                        if not worker.cancelled() and worker.exception() is None:
                            _close_unstarted_result(worker.result())
                        raise
                else:
                    try:
                        result = await asyncio.shield(worker)
                    except asyncio.CancelledError:
                        # The thread still holds its permits. Track its real
                        # result without leaving a Task for asyncio.run to drain.
                        detach_extension_task(
                            worker,
                            extension_name=extension_name,
                            description="worker",
                        )
                        raise
            if inspect.isawaitable(result):
                return await result
            return result
    except SystemExit as exc:
        # A library can call sys.exit() on a missing dependency or option.
        # Let the callback owner handle it before it escapes an asyncio Task.
        raise ExtensionTaskExitError("Extension callback called sys.exit()") from exc
    finally:
        state.users -= 1
        _forget_owner(extension_name, state)


async def invoke_lifecycle_handler(
    handler: Callable[[], Any],
    *,
    extension_name: str,
    description: str,
    cancel_on_timeout: bool,
) -> Any:
    """Invoke one lifecycle callback; stop waiting for it at the lifecycle deadline.

    At the deadline the callback is detached and ``ExtensionHandlerTimeoutError``
    raised, so Extension code - even code that ignores cancellation or blocks a
    worker thread - cannot hold its caller. With *cancel_on_timeout* the
    callback is also asked to cancel; without it, it keeps running unchanged.
    Cancelling the caller cancels the callback and propagates. A detached
    callback's later failure is still logged.
    """
    return await invoke_isolated_handler(
        handler,
        extension_name=extension_name,
        description=description,
        timeout_seconds=_LIFECYCLE_HANDLER_TIMEOUT_SECONDS,
        cancel_on_timeout=cancel_on_timeout,
    )


async def invoke_isolated_handler(
    handler: Callable[..., Any],
    *arguments: Any,
    extension_name: str,
    description: str,
    timeout_seconds: float | None = None,
    cancel_on_timeout: bool = True,
    settle_on_cancel: bool = False,
    **keyword_arguments: Any,
) -> Any:
    """Keep callback self-cancellation separate from cancellation of its caller."""
    task = asyncio.create_task(
        _run_extension_handler(
            handler,
            *arguments,
            extension_name=extension_name,
            settle_on_cancel=settle_on_cancel,
            **keyword_arguments,
        )
    )
    return await _wait_for_handler(
        task,
        extension_name=extension_name,
        description=description,
        timeout_seconds=timeout_seconds,
        cancel_on_timeout=cancel_on_timeout,
        settle_on_cancel=settle_on_cancel,
    )


async def wait_for_channel_drain(work: Coroutine[Any, Any, None], *, extension_name: str) -> None:
    # The host must withdraw the old platform even if the Extension's own
    # callback admission is quarantined. Its admitted stop work may finish later.
    with extension_task_context(extension_name):
        task = asyncio.create_task(work)
    await _wait_for_handler(
        task,
        extension_name=extension_name,
        description="Channel drain",
        timeout_seconds=_LIFECYCLE_HANDLER_TIMEOUT_SECONDS,
        cancel_on_timeout=False,
        settle_on_cancel=False,
    )


async def _wait_for_handler(
    task: asyncio.Task[Any],
    *,
    extension_name: str,
    description: str,
    timeout_seconds: float | None,
    cancel_on_timeout: bool,
    settle_on_cancel: bool,
) -> Any:
    try:
        done, _ = await _wait({task}, timeout=timeout_seconds)
    except asyncio.CancelledError:
        if settle_on_cancel:
            try:
                await cancel_and_wait(task)
            except Exception:
                _LOGGER.error(
                    "Extension %r cancelled %s raised", extension_name, description, exc_info=True
                )
        else:
            task.cancel()
            detach_extension_task(task, extension_name=extension_name, description=description)
        raise
    if not done:
        if cancel_on_timeout:
            task.cancel()
        detach_extension_task(task, extension_name=extension_name, description=description)
        assert timeout_seconds is not None
        raise ExtensionHandlerTimeoutError(timeout_seconds)
    if task.cancelled():
        # The wait above, not the child result, carries caller cancellation.
        raise RuntimeError("Extension callback cancelled itself")
    return task.result()


def detach_extension_task(
    task: asyncio.Future[Any],
    *,
    extension_name: str,
    description: str,
) -> None:
    """Keep abandoned Extension work referenced and log its failure after detachment."""
    # Tasks need a strong owner. A worker completion is already owned by the
    # worker thread until it returns, including after its Event Loop closes.
    if isinstance(task, asyncio.Task):
        _detached_tasks.add(task)
    state = _owner_state(extension_name)
    state.detached.add(task)

    def finished(completed: asyncio.Future[Any]) -> None:
        if isinstance(completed, asyncio.Task):
            _detached_tasks.discard(completed)
        state.detached.discard(completed)
        _forget_owner(extension_name, state)
        if completed.cancelled():
            return
        try:
            result = completed.result()
            _close_unstarted_result(result)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            _LOGGER.error(
                "Extension %r detached %s raised: %s",
                extension_name,
                description,
                exc,
                exc_info=True,
            )

    task.add_done_callback(finished)


def _close_unstarted_result(result: Any) -> None:
    if inspect.iscoroutine(result) and inspect.getcoroutinestate(result) == inspect.CORO_CREATED:
        result.close()


async def wait_for_extension_callbacks(extension_name: str) -> None:
    """Wait for previously detached callbacks without cancelling their admitted work.

    An observation may keep its latest invalidations queued while a timed-out
    callback finishes. Cancelling this wait never transfers cancellation to the
    detached callbacks; the caller can still retire its own subscription promptly.
    """
    while True:
        owners = _owner_callbacks.get(asyncio.get_running_loop())
        state = owners.get(extension_name) if owners is not None else None
        pending = () if state is None else tuple(task for task in state.detached if not task.done())
        if not pending:
            return
        await asyncio.wait(pending)


def _log_slow_extension_handler(
    *,
    extension_name: str,
    handler_kind: str,
    started_at: float,
) -> None:
    elapsed = time.perf_counter() - started_at
    if elapsed < _SLOW_EXTENSION_HANDLER_SECONDS:
        return
    _LOGGER.warning(
        "Extension %r %s handler completed slowly (duration=%.3fs)",
        extension_name,
        handler_kind,
        elapsed,
    )


HANDLER_FAILED = object()


async def invoke_lifecycle_fail_open(
    phase: str, extension_name: str, handler: LifecycleHandler
) -> None:
    """Call one lifecycle handler with fail-open isolation (logs at ``error``).

    A handler that exceeds the lifecycle deadline is asked to cancel and
    detached, so it cannot hold startup, shutdown, reload or disable.
    """
    try:
        await invoke_lifecycle_handler(
            handler,
            extension_name=extension_name,
            description=f"{phase} handler",
            cancel_on_timeout=True,
        )
    except ExtensionHandlerTimeoutError as exc:
        _LOGGER.error(
            "Extension %r %s handler %s; continuing without it",
            extension_name,
            phase,
            exc,
        )
    except Exception as exc:
        _LOGGER.error(
            "Extension %r %s handler raised: %s",
            extension_name,
            phase,
            exc,
            exc_info=True,
        )


async def invoke_hook_fail_open(
    event: str,
    extension_name: str,
    handler: HookHandler,
    ctx: HookContext,
    payload: dict[str, Any],
    retry_after: dict[tuple[str, str, int], float],
    handler_id: int,
) -> Any:
    """Call one handler with per-handler exception isolation.

    Skip failed observations. If the owner cannot start a policy check, deny
    this Tool call before execution.
    """
    started_at = time.perf_counter()
    key = (extension_name, event, handler_id)
    previous = retry_after.get(key)
    if previous is not None:
        now = time.monotonic()
        if now < previous:
            return HANDLER_FAILED
        # Admit one probe after the pause; concurrent Runs still skip this Hook.
        retry_after[key] = now + _HOOK_HANDLER_TIMEOUT_SECONDS
    active = True

    def add_note(text: str) -> None:
        if active:
            ctx.add_note(text)

    try:
        result = await invoke_isolated_handler(
            handler,
            replace(ctx, add_note=add_note),
            extension_name=extension_name,
            description=f"{event} handler",
            timeout_seconds=None if event == "tool_call" else _HOOK_HANDLER_TIMEOUT_SECONDS,
            **payload,
        )
        if previous is not None:
            retry_after.pop(key, None)
        return result
    except ExtensionCallbackBusyError:
        if event == "tool_call":
            return Deny(
                "An earlier callback is still running, so this Extension "
                "could not check the Tool call."
            )
        return HANDLER_FAILED
    except ExtensionHandlerTimeoutError as exc:
        if event == "tool_call":
            # The Tool decision itself has no deadline. A timeout it reports
            # from an inner operation must never suppress a later decision.
            _LOGGER.warning(
                "Extension %r tool_call handler raised: %s", extension_name, exc, exc_info=True
            )
            return HANDLER_FAILED
        retry_after[key] = time.monotonic() + _HOOK_HANDLER_TIMEOUT_SECONDS
        _LOGGER.warning(
            "Extension %r %s handler %s; temporarily skipping this Hook", extension_name, event, exc
        )
        return HANDLER_FAILED
    except Exception as exc:
        _LOGGER.warning(
            "Extension %r %s handler raised: %s",
            extension_name,
            event,
            exc,
            exc_info=True,
        )
        return HANDLER_FAILED
    finally:
        active = False
        _log_slow_extension_handler(
            extension_name=extension_name,
            handler_kind=event,
            started_at=started_at,
        )
