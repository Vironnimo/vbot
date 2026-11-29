"""Keep a library's process exit inside the asyncio Task an Extension started."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_owner: ContextVar[str | None] = ContextVar("vbot_extension_task_owner", default=None)


class ExtensionTaskExitError(RuntimeError):
    """An Extension descendant called sys.exit() in its own Task."""


class _ExtensionTaskFactory:
    def __init__(self, previous: Callable[..., Any] | None) -> None:
        self.previous = previous

    def __call__(
        self, loop: asyncio.AbstractEventLoop, coro: Coroutine[Any, Any, Any], **kwargs: Any
    ) -> asyncio.Future[Any]:
        context = kwargs.get("context")
        owner = _owner.get() if context is None else context.get(_owner)
        submitted = coro
        started = False
        if owner is not None:

            async def guard() -> Any:
                nonlocal started
                started = True
                try:
                    return await coro
                except SystemExit as error:
                    # asyncio re-raises SystemExit out of a Task step before
                    # its waiter, TaskGroup or done callback can catch it.
                    raise ExtensionTaskExitError(
                        f"Extension {owner!r} task called sys.exit()"
                    ) from error

            submitted = guard()
        try:
            task = (
                asyncio.Task(submitted, loop=loop, **kwargs)
                if self.previous is None
                else self.previous(loop, submitted, **kwargs)
            )
        except BaseException:
            if owner is not None and not started:
                submitted.close()
                coro.close()
            raise
        if owner is not None:

            def close_unstarted(_: asyncio.Future[Any]) -> None:
                if not started:
                    coro.close()

            task.add_done_callback(close_unstarted)
        return task


@contextmanager
def extension_task_context(owner: str | None) -> Iterator[None]:
    """Guard Tasks inheriting this callback's context, including later descendants."""
    if owner is None:
        yield
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # A synchronous worker may submit to the serving loop from this context.
        pass
    else:
        previous = loop.get_task_factory()
        if not isinstance(previous, _ExtensionTaskFactory):
            loop.set_task_factory(_ExtensionTaskFactory(previous))
    token = _owner.set(owner)
    try:
        yield
    finally:
        _owner.reset(token)
