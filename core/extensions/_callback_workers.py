"""Process-lifetime workers for synchronous Extension callbacks."""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import Executor, Future
from contextvars import Context, copy_context
from functools import partial
from queue import Empty, Queue, ShutDown
from typing import Any, override


class CallbackExecutor(Executor):
    """Reuse a fixed number of daemon threads without an interpreter-exit join.

    ThreadPoolExecutor joins even daemon threads it owns on interpreter exit.
    An Extension callback can block forever in user code after host shutdown.
    """

    def __init__(self, max_workers: int) -> None:
        self._limit = max_workers
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._jobs: Queue[tuple[Future[Any], Callable[[], Any]]] = Queue()
        self._outstanding = 0
        self._closed = False

    @override
    def submit[T, **P](self, fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> Future[T]:
        future: Future[T] = Future()
        call = partial(copy_context().run, fn, *args, **kwargs)
        with self._lock:
            if self._closed:
                raise RuntimeError("Extension callback executor is closed")
            if self._outstanding >= len(self._threads) and len(self._threads) < self._limit:
                thread = threading.Thread(
                    target=self._work,
                    name=f"vbot-extension_{len(self._threads)}",
                    daemon=True,
                    context=Context(),
                )
                thread.start()
                self._threads.append(thread)
            self._jobs.put((future, call))
            self._outstanding += 1
        return future

    def _work(self) -> None:
        while True:
            try:
                future, call = self._jobs.get()
            except ShutDown:
                return
            try:
                if future.set_running_or_notify_cancel():
                    try:
                        result = call()
                    except BaseException as exc:
                        future.set_exception(exc)
                    else:
                        future.set_result(result)
                        del result
            finally:
                # An idle worker must not retain a callback, its context, or its result.
                del future, call
                self._jobs.task_done()
                with self._lock:
                    self._outstanding -= 1

    @override
    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        queued: list[Future[Any]] = []
        with self._lock:
            self._closed = True
            if cancel_futures:
                while True:
                    try:
                        future, _ = self._jobs.get_nowait()
                    except Empty, ShutDown:
                        break
                    queued.append(future)
                    self._outstanding -= 1
                    self._jobs.task_done()
            self._jobs.shutdown()
        for future in queued:
            future.cancel()
        if wait:
            for thread in self._threads:
                thread.join()
