"""Bounded worker pools and ordered workers for blocking in-process work.

``asyncio.to_thread`` protects the Event Loop, but every call shares the loop's
default executor and submits work before any application-level backpressure can
apply.  This module owns the stronger cross-domain boundary: a named dedicated
executor, a per-Event-Loop admission limit, and cancellation that does not report
completion while an already-started worker is still mutating process state.

``OrderedWorker`` is the single-thread variant for owners whose operations must
run in exactly the order the Event Loop submitted them, such as full-document
snapshots written by a scheduler and by operator edits.

``SharedRefresh`` lets concurrent callers of a rescan share runs while each still
gets one that started after its call.

Every pool records its admission wait and run durations
(``worker_pool.<name>.wait`` / ``.run``, the latter in the worker thread) and its
``.active`` / ``.waiting`` gauges; an ordered worker records
``worker_pool.<name>.run``. During a
performance recording they also appear on the ``worker pool <name>`` track.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import weakref
from collections.abc import Awaitable, Callable, Hashable
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from time import perf_counter
from typing import Any, cast

from core.performance.performance import measure, record_span, set_gauge
from core.utils._daemon_executor import DaemonExecutor
from core.utils.errors import VBotError
from core.utils.logging import get_logger
from core.utils.ssh_authority import scoped_ssh_work, ssh_work_authority

# Admission waits shorter than this stay histogram-only in recordings.
_WAIT_SPAN_MIN_MS = 1.0

_LOGGER = get_logger("utils.workers")


class _Occupancy:
    """Process-wide occupancy of a metric label, including all owner instances."""

    def __init__(self, name: str) -> None:
        self.track = f"worker pool {name}"
        self.active_metric = f"worker_pool.{name}.active"
        self.waiting_metric = f"worker_pool.{name}.waiting"
        self.active = 0
        self.waiting = 0
        self.lock = threading.Lock()

    def count_active(self, delta: int) -> None:
        with self.lock:
            self.active += delta
            set_gauge(self.active_metric, self.active, track=self.track)

    def count_waiting(self, delta: int) -> None:
        with self.lock:
            self.waiting += delta
            set_gauge(self.waiting_metric, self.waiting, track=self.track)


_occupancy_by_name: weakref.WeakValueDictionary[str, _Occupancy] = weakref.WeakValueDictionary()
_occupancy_lock = threading.Lock()


def _occupancy(name: str) -> _Occupancy:
    with _occupancy_lock:
        counts = _occupancy_by_name.get(name)
        if counts is None:
            _occupancy_by_name[name] = counts = _Occupancy(name)
        return counts


class BoundedWorkerPool:
    """Run blocking callables in one dedicated, backpressured executor.

    The semaphore is loop-local because asyncio synchronization primitives must
    never be shared across loops.  The executor is process-wide for this pool and
    may safely serve those loops; ``ThreadPoolExecutor`` creates its threads lazily.
    """

    def __init__(
        self, *, name: str, max_workers: int, executor: Executor | None = None, daemon: bool = False
    ) -> None:
        if not name:
            raise ValueError("Worker pool name must be non-empty")
        if max_workers < 1:
            raise ValueError("Worker pool max_workers must be at least 1")
        self._max_workers = max_workers
        self._track = f"worker pool {name}"
        self._wait_metric = f"worker_pool.{name}.wait"
        self._run_metric = f"worker_pool.{name}.run"
        self._occupancy = _occupancy(name)
        if executor is None:
            if daemon:
                executor = DaemonExecutor(max_workers, name=name)
                # An idle daemon waits on its queue until the last owner releases it.
                weakref.finalize(self, executor.shutdown, wait=False)
            else:
                executor = ThreadPoolExecutor(
                    max_workers=max_workers, thread_name_prefix=f"vbot-{name}"
                )
        elif daemon:
            raise ValueError("A custom executor owns its thread lifecycle")
        self._executor = executor
        # A contended Semaphore binds its loop strongly. Keep the semaphore weak:
        # waiters and submitted work retain it through the last release.
        self._semaphores: weakref.WeakValueDictionary[
            asyncio.AbstractEventLoop, asyncio.Semaphore
        ] = weakref.WeakValueDictionary()

    @property
    def max_workers(self) -> int:
        """Return the maximum number of admitted worker calls."""
        return self._max_workers

    def submit_observation[T](self, function: Callable[[], T]) -> Future[T]:
        """Queue a shared read on this executor. The caller must coalesce observations."""
        entered = perf_counter()
        self._occupancy.count_waiting(1)

        def observe() -> T:
            self._occupancy.count_waiting(-1)
            self._occupancy.count_active(1)
            try:
                record_span(
                    self._wait_metric,
                    entered,
                    track=self._track,
                    name="wait",
                    min_span_ms=_WAIT_SPAN_MIN_MS,
                )
                return function()
            finally:
                self._occupancy.count_active(-1)

        try:
            future = self._submit_admitted(observe, (), {})
        except BaseException:
            self._occupancy.count_waiting(-1)
            raise
        future.add_done_callback(
            lambda done: self._occupancy.count_waiting(-1) if done.cancelled() else None
        )
        return future

    async def run[WorkerResult](
        self,
        function: Callable[..., WorkerResult],
        *arguments: Any,
        **keyword_arguments: Any,
    ) -> WorkerResult:
        """Run one callable without blocking the Event Loop.

        Cancellation while waiting for admission starts no worker.  Once the
        callable has started, cancellation is deferred until it settles.  Python
        cannot stop a worker thread safely; waiting keeps the semaphore honest and
        prevents callers from treating an in-flight mutation as abandoned.
        """
        return await self._run_with_guard(None, function, arguments, keyword_arguments)

    async def run_guarded[WorkerResult](
        self,
        guard: Callable[[], Awaitable[None]],
        function: Callable[..., WorkerResult],
        *arguments: Any,
        **keyword_arguments: Any,
    ) -> WorkerResult:
        """Run a guard after admission and immediately before submitting the worker."""
        return await self._run_with_guard(guard, function, arguments, keyword_arguments)

    async def _run_with_guard[WorkerResult](
        self,
        guard: Callable[[], Awaitable[None]] | None,
        function: Callable[..., WorkerResult],
        arguments: tuple[Any, ...],
        keyword_arguments: dict[str, Any],
    ) -> WorkerResult:
        future = await self.submit_guarded(guard, function, *arguments, **keyword_arguments)
        return await settle_before_cancelling(
            future, on_late_failure=partial(_log_late_failure, worker_call_name(function))
        )

    async def submit_guarded[WorkerResult](
        self,
        guard: Callable[[], Awaitable[None]] | None,
        function: Callable[..., WorkerResult],
        /,
        *arguments: Any,
        **keyword_arguments: Any,
    ) -> asyncio.Future[WorkerResult]:
        """Admit one worker and return its completion for owners that can detach.

        Keep this future uncancelled. A cancellable observer can await it via
        asyncio.shield; admission belongs to the worker until real settlement.
        """
        semaphore = self._semaphore()
        loop = asyncio.get_running_loop()
        entered = perf_counter()

        def release(_: Future[WorkerResult]) -> None:
            self._occupancy.count_active(-1)
            # The worker can finish after a detachable owner's loop has closed.
            # Count the real completion even when there are no local waiters left.
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(semaphore.release)

        self._occupancy.count_waiting(1)
        try:
            await semaphore.acquire()
        finally:
            self._occupancy.count_waiting(-1)
        self._occupancy.count_active(1)
        try:
            record_span(
                self._wait_metric,
                entered,
                track=self._track,
                name="wait",
                min_span_ms=_WAIT_SPAN_MIN_MS,
            )
            if guard is not None:
                await guard()
            future = self._submit_admitted(function, arguments, keyword_arguments)
        except BaseException:
            self._occupancy.count_active(-1)
            semaphore.release()
            raise
        future.add_done_callback(release)
        return asyncio.wrap_future(future)

    def _submit_admitted[WorkerResult](
        self,
        function: Callable[..., WorkerResult],
        arguments: tuple[Any, ...],
        keyword_arguments: dict[str, Any],
    ) -> Future[WorkerResult]:
        name = worker_call_name(function)
        call: Callable[[], WorkerResult] = partial(
            self._run_measured, name, function, arguments, keyword_arguments
        )
        allowed = ssh_work_authority()
        if allowed is not True:
            call = partial(scoped_ssh_work, allowed, call)
        return _submit_worker(self._executor, call)

    def _run_measured[WorkerResult](
        self,
        name: str,
        function: Callable[..., WorkerResult],
        arguments: tuple[Any, ...],
        keyword_arguments: dict[str, Any],
    ) -> WorkerResult:
        # Measured in the worker thread: the callable's own time, without the
        # Event Loop's delay in taking the result back, which a busy loop
        # stretches far beyond the work (``event_loop.lag`` shows that delay).
        with measure(self._run_metric, track=self._track, name=name, source=name):
            return function(*arguments, **keyword_arguments)

    def _semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        semaphore = self._semaphores.get(loop)
        if semaphore is None:
            semaphore = asyncio.Semaphore(self._max_workers)
            self._semaphores[loop] = semaphore
        return semaphore

    def shutdown(self, *, wait: bool = True) -> None:
        """Reject new submissions and release an owner's executor on shutdown."""
        self._executor.shutdown(wait=wait, cancel_futures=True)


class OwnerWorkerPools[Key: Hashable]:
    """Give each active resource its own execution capacity under one metric label.

    A submission and its completion callback retain their pool during execution.
    Once its callers release the last reference, an idle owner's threads retire.
    """

    def __init__(self, *, name: str, max_workers: int) -> None:
        self._name = name
        self._max_workers = max_workers
        self._pools: weakref.WeakValueDictionary[Key, BoundedWorkerPool] = (
            weakref.WeakValueDictionary()
        )
        self._lock = threading.Lock()

    def for_owner(self, key: Key) -> BoundedWorkerPool:
        with self._lock:
            pool = self._pools.get(key)
            if pool is None:
                pool = BoundedWorkerPool(
                    name=self._name, max_workers=self._max_workers, daemon=True
                )
                self._pools[key] = pool
            return pool


class OrderedWorker:
    """Run blocking callables on one dedicated thread, strictly in submission order.

    Submission order is the order of the ``call``, ``call_async`` and ``hand_off``
    calls, so an owner that snapshots its state and submits the write in one
    synchronous step gets its snapshots on disk in the order it took them, from
    the Event Loop and from synchronous callers alike.

    A submitted operation always runs. Cancelling a ``call_async`` caller defers
    the cancellation until its operation has settled, as ``BoundedWorkerPool``
    does, so shutdown never abandons a half-finished write. ``drain`` waits for
    every operation submitted so far.
    """

    def __init__(self, *, name: str) -> None:
        if not name:
            raise ValueError("Ordered worker name must be non-empty")
        self._track = f"worker pool {name}"
        self._run_metric = f"worker_pool.{name}.run"
        self._local = threading.local()
        self._executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix=f"vbot-{name}",
            initializer=self._mark_worker_thread,
        )
        self._hand_offs = 0
        self._hand_offs_lock = threading.Lock()

    def call[OrderedResult](self, operation: Callable[[], OrderedResult]) -> OrderedResult:
        """Run *operation* after all earlier work and wait for it, blocking the caller.

        For synchronous callers only; on the worker thread itself it runs inline.
        """
        if getattr(self._local, "is_worker_thread", False):
            return operation()
        return self._submit(operation).result()

    async def call_async[OrderedResult](
        self, operation: Callable[[], OrderedResult]
    ) -> OrderedResult:
        """Run *operation* after all earlier work without blocking the Event Loop."""
        return await settle_before_cancelling(
            asyncio.wrap_future(self._submit(operation)),
            on_late_failure=partial(_log_late_failure, worker_call_name(operation)),
        )

    def hand_off(self, operation: Callable[[], None], *, limit: int) -> bool:
        """Queue *operation* without waiting; ``False`` when *limit* hand-offs are pending.

        The operation must handle its own failures: nobody observes its result.
        """
        with self._hand_offs_lock:
            if self._hand_offs >= limit:
                return False
            self._hand_offs += 1
        try:
            future = self._submit(operation)
        except BaseException:
            self._settle_hand_off()
            raise
        future.add_done_callback(lambda _future: self._settle_hand_off())
        return True

    async def drain(self) -> None:
        """Wait until every operation submitted so far has finished."""
        await self.call_async(_nothing)

    def _submit[OrderedResult](
        self, operation: Callable[[], OrderedResult]
    ) -> Future[OrderedResult]:
        return _submit_worker(self._executor, partial(self._run_measured, operation))

    def _run_measured[OrderedResult](self, operation: Callable[[], OrderedResult]) -> OrderedResult:
        name = worker_call_name(operation)
        with measure(self._run_metric, track=self._track, name=name, source=name):
            return operation()

    def _settle_hand_off(self) -> None:
        with self._hand_offs_lock:
            self._hand_offs -= 1

    def _mark_worker_thread(self) -> None:
        self._local.is_worker_thread = True


def _submit_worker[T](executor: Executor, operation: Callable[[], T]) -> Future[T]:
    # ThreadPoolExecutor queues work before starting a thread. If thread creation
    # fails, even an existing worker may pick up the rejected item. Wait for
    # successful submission before allowing any effects of the operation.
    admitted = Future[None]()

    def run() -> T:
        admitted.result()
        return operation()

    try:
        future = executor.submit(run)
    except BaseException:
        admitted.cancel()
        raise
    admitted.set_result(None)
    return future


async def settle_before_cancelling[SettledResult](
    work: Awaitable[SettledResult],
    *,
    on_late_failure: Callable[[BaseException], None] | None = None,
) -> SettledResult:
    """Await *work*; when the caller is cancelled meanwhile, let *work* finish first.

    For work that mutates state and must not be seen as abandoned halfway, such
    as a started worker call or an edit that saves and then updates memory.
    Waiting never cancels *work*. If the wait is interrupted, that exception is
    re-raised once *work* has settled and wins over a late failure of it; repeated
    cancellations keep waiting. Nobody receives such a late failure, so it goes to
    *on_late_failure*, which reports it in the owner's words. Without one it is
    logged here: an expected ``VBotError`` at WARNING, anything else at ERROR
    with its traceback.
    """
    report = on_late_failure or partial(_log_late_failure, _work_name(work))
    future = asyncio.ensure_future(work)
    try:
        # Unlike a cancelled ``asyncio.shield``, which marks a late failure as
        # retrieved without reporting it, waiting leaves the failure to this owner.
        await asyncio.wait((future,))
    except BaseException:
        while not future.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait((future,))
        if not future.cancelled() and (error := future.exception()) is not None:
            report(error)
        raise
    return future.result()


async def cancel_and_wait(*tasks: asyncio.Task[Any]) -> None:
    """Cancel owned tasks and drain them before propagating caller cancellation.

    Cancellation of a child is expected; cancellation of this caller remains
    authoritative. Retrieve every child's failure, even when an earlier child
    failed, and propagate the first failure when the caller was not cancelled.
    """
    if not tasks:
        return
    for task in tasks:
        task.cancel()

    async def drain() -> None:
        await asyncio.wait(tasks)
        errors = [task.exception() for task in tasks if not task.cancelled()]
        for error in errors:
            if error is not None:
                raise error

    await settle_before_cancelling(drain())


class CancellationGraceExpiredError(TimeoutError):
    """Admitted work did not finish within its cancellation grace period."""


async def finish_despite_cancel[FinishedResult](
    work: Awaitable[FinishedResult],
    *,
    cancellation_allowed: Callable[[], bool] | None = None,
    grace_seconds: float | None = None,
) -> FinishedResult:
    """Await *work* and return its result, even when the caller is cancelled meanwhile.

    For work whose result must reach the caller once it has begun, because its
    effect cannot be taken back, such as a started Sub-Agent whose Parent must
    receive the start result. Unlike :func:`settle_before_cancelling`, the
    cancellation is absorbed: the caller returns the result normally, and an
    enclosing ``asyncio.timeout`` does not expire. A failure of *work* propagates.

    With ``cancellation_allowed``, absorb only cancellations the owner permits;
    any other cancellation stops and drains the work, even if it just finished.
    ``grace_seconds`` bounds the wait from the first absorbed cancellation, then
    stops and drains the work and raises ``CancellationGraceExpiredError``. A timeout
    raised by the work itself remains its own failure.
    """
    future = asyncio.ensure_future(work)
    deadline: float | None = None
    try:
        while True:
            try:
                if deadline is None:
                    return await asyncio.shield(future)
                remaining = max(0, deadline - asyncio.get_running_loop().time())
                done, _ = await asyncio.wait((future,), timeout=remaining)
                if not done:
                    raise CancellationGraceExpiredError
                return future.result()
            except asyncio.CancelledError:
                if cancellation_allowed is not None and not cancellation_allowed():
                    raise
                if future.done():
                    return future.result()
                if grace_seconds is not None and deadline is None:
                    deadline = asyncio.get_running_loop().time() + grace_seconds
    finally:
        if not future.done():
            future.cancel()
            await finish_despite_cancel(asyncio.gather(future, return_exceptions=True))
        elif not future.cancelled():
            # Retrieve a failure even if authoritative caller cancellation won the race.
            future.exception()


_NO_MARK = object()


@dataclass
class _RefreshState[T]:
    """Runs for one Event Loop, retained only by its active callers and tasks."""

    running: tuple[asyncio.Task[T], object] | None = None
    waiting: asyncio.Task[T] | None = None


class SharedRefresh[RefreshResult]:
    """Run one refresh at a time and share it among callers, fresh for each of them.

    For a refresh that rereads state others may have changed, such as a rescan
    of files: :meth:`run` returns the outcome of a run that started after the
    call, so a caller sees every change made before it asked. Every caller
    arriving before a run starts shares it. A caller arriving while a run is in
    progress waits for the one follow-up run that starts when the running one
    settles, so at most one run waits behind the running one however many
    callers come. ``start_mark`` is read when a run starts; a caller that passes
    an equal ``current_mark`` joins the running run instead, because nothing it
    depends on has changed since that run began. Finished runs are not kept.

    Callers wait with :func:`settle_before_cancelling`: cancelling one never
    cancels a run the others share. The state is per Event Loop.
    """

    def __init__(
        self,
        refresh: Callable[[], Awaitable[RefreshResult]],
        *,
        name: str,
        start_mark: Callable[[], object] | None = None,
    ) -> None:
        self._refresh = refresh
        self._name = name
        self._start_mark = start_mark
        self._states: weakref.WeakValueDictionary[
            asyncio.AbstractEventLoop, _RefreshState[RefreshResult]
        ] = weakref.WeakValueDictionary()

    async def run(self, *, current_mark: object = _NO_MARK) -> RefreshResult:
        """Return a run that started after this call, or the still-current running one."""
        loop = asyncio.get_running_loop()
        state = self._states.get(loop)
        if state is None:
            state = _RefreshState()
            self._states[loop] = state
        waiting = state.waiting
        if waiting is not None and not waiting.done():
            return await settle_before_cancelling(waiting)
        running = state.running
        previous: asyncio.Task[RefreshResult] | None = None
        if running is not None and not running[0].done():
            if current_mark is not _NO_MARK and current_mark == running[1]:
                return await settle_before_cancelling(running[0])
            previous = running[0]
        task = loop.create_task(self._start(state, previous), name=self._name)
        # An eager task factory may already have started the refresh.
        if state.running is None or state.running[0] is not task:
            state.waiting = task
        return await settle_before_cancelling(task)

    async def _start(
        self,
        state: _RefreshState[RefreshResult],
        previous: asyncio.Task[RefreshResult] | None,
    ) -> RefreshResult:
        if previous is not None:
            # The previous run's outcome belongs to its own callers.
            await asyncio.wait((previous,))
        task = cast("asyncio.Task[RefreshResult]", asyncio.current_task())
        state.waiting = None
        state.running = (task, self._start_mark() if self._start_mark is not None else _NO_MARK)
        try:
            return await self._refresh()
        finally:
            state.running = None


def _log_late_failure(work: str, error: BaseException) -> None:
    if isinstance(error, VBotError):
        _LOGGER.warning(
            "Work failed after its caller was interrupted (work=%s error=%s)",
            work,
            type(error).__name__,
        )
        return
    _LOGGER.error(
        "Work failed after its caller was interrupted (work=%s error=%s)",
        work,
        type(error).__name__,
        exc_info=error,
    )


def _work_name(work: Awaitable[Any]) -> str:
    """Return the code name of *work* for logs; never its arguments or content."""
    source: object = work.get_coro() if isinstance(work, asyncio.Task) else work
    return getattr(source, "__qualname__", None) or type(work).__name__


def _nothing() -> None:
    return None


def worker_call_name(function: Callable[..., Any]) -> str:
    """Return a code identifier for span names; never arguments or content."""
    while isinstance(function, partial):
        function = function.func
    return getattr(function, "__qualname__", None) or type(function).__name__
