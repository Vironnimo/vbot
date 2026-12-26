"""Bounded callback execution, lifecycle deadlines and slow-handler diagnostics."""

from __future__ import annotations

import asyncio
import copy
import inspect
import threading
import time
import weakref
from collections.abc import Awaitable, Callable, Coroutine
from concurrent.futures import Future
from contextvars import copy_context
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
from core.utils.logging import get_logger
from core.utils.workers import OwnerWorkerPools, cancel_and_wait, settle_before_cancelling

_LOGGER = get_logger("extensions")
_OWNER_WORKER_LIMIT = 4
_SLOW_EXTENSION_HANDLER_SECONDS = 1.0
# Startup, shutdown and quiesce each get this long before their caller moves on.
_LIFECYCLE_HANDLER_TIMEOUT_SECONDS = 30.0
# Observers and transformations run on the critical path of every participating Run.
_HOOK_HANDLER_TIMEOUT_SECONDS = 30.0
_EXTENSION_WORKERS = OwnerWorkerPools[str](name="extension", max_workers=_OWNER_WORKER_LIMIT)
_worker = threading.local()
_detached_tasks: set[asyncio.Task[Any]] = set()
_wait = asyncio.wait


@dataclass
class _OwnerCallbacks:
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


def on_extension_worker(owner: str) -> bool:
    return getattr(_worker, "owner", None) == owner


def _on_worker[T](owner: str, callback: Callable[[], T]) -> T:
    _worker.owner = owner
    try:
        return callback()
    finally:
        del _worker.owner


def submit_extension_observation[T](owner: str, callback: Callable[[], T]) -> Future[T]:
    """Submit a coalesced read to the same physical workers as this owner's callbacks."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        _check_owner_available(_owner_state(owner))
    with extension_task_context(owner):
        return _EXTENSION_WORKERS.for_owner(owner).submit_observation(
            partial(copy_context().run, _on_worker, owner, callback)
        )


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
    before_sync_handler: Callable[[], Awaitable[None]] | None,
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
                    if before_sync_handler is not None:
                        await before_sync_handler()
                        _check_owner_available(state)

                def invoke_sync() -> Any:
                    try:
                        return handler(*arguments, **keyword_arguments)
                    except SystemExit as exc:
                        raise ExtensionTaskExitError(
                            "Extension callback called sys.exit()"
                        ) from exc

                # The pool belongs to the name across registrations. Admission
                # rechecks quarantine, and the thread holds capacity until it exits.
                workers = _EXTENSION_WORKERS.for_owner(extension_name)
                worker = await workers.submit_guarded(
                    require_owner_available,
                    copy_context().run,
                    _on_worker,
                    extension_name,
                    invoke_sync,
                )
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
                        # The thread still holds its slot. Track its real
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
    before_sync_handler: Callable[[], Awaitable[None]] | None = None,
    **keyword_arguments: Any,
) -> Any:
    """Keep callback self-cancellation separate from cancellation of its caller."""
    task = asyncio.create_task(
        _run_extension_handler(
            handler,
            *arguments,
            extension_name=extension_name,
            settle_on_cancel=settle_on_cancel,
            before_sync_handler=before_sync_handler,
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


def _guard_current_handler(
    handler: Callable[..., Any], current: Callable[[], bool]
) -> Callable[..., Any]:
    """Check registration at invocation, including after worker admission waits.

    A running handler may finish; one waiting behind another callback or for a
    worker must not start after its registration has been removed.
    """
    if inspect.iscoroutinefunction(handler):

        async def asynchronous(*args: Any, **kwargs: Any) -> Any:
            if not current():
                return HANDLER_FAILED
            return await handler(*args, **kwargs)

        return asynchronous

    def synchronous(*args: Any, **kwargs: Any) -> Any:
        if not current():
            return HANDLER_FAILED
        return handler(*args, **kwargs)

    return synchronous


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


async def invoke_config_change(
    name: str,
    handler: Callable[..., Any],
    previous: dict[str, Any],
    current: dict[str, Any],
    available: Callable[[], bool],
) -> None:
    """Recheck the live declaration on the handler's own worker or Event Loop."""
    if inspect.iscoroutinefunction(handler):

        async def invoke_async() -> None:
            if available():
                await handler(copy.deepcopy(previous), copy.deepcopy(current))

        invoke: Callable[[], Any] = invoke_async
    else:

        def invoke_sync() -> Any:
            if available():
                return handler(copy.deepcopy(previous), copy.deepcopy(current))
            return None

        invoke = invoke_sync
    await invoke_lifecycle_fail_open("config change", name, invoke)
