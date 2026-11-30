"""Deadline and admission for optional Tool presentation callbacks."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from concurrent.futures import Future
from time import monotonic

from core.utils.workers import OwnerWorkerPools

type _Owner = tuple[str, ...]
type _Payload = dict[str, object] | None
# A summary is optional on the path to executing a Tool and publishing its result.
_DISPLAY_SECONDS = 0.25
_builtin = OwnerWorkerPools[_Owner](name="tool_display", max_workers=1)
_lock = threading.RLock()
_pending: dict[_Owner, tuple[Future[_Payload], float]] = {}


async def observe_display(
    owner: _Owner,
    extension: str | None,
    current: Callable[[], bool],
    build: Callable[[Callable[[], None]], _Payload],
) -> _Payload | None:
    """Allow one physical display per owner, leaving its other workers free for handlers."""
    from core.extensions._callbacks import submit_extension_observation

    deadline = monotonic() + _DISPLAY_SECONDS

    def require_current() -> None:
        if monotonic() >= deadline or not current():
            raise RuntimeError("Tool display observation expired")

    def render() -> _Payload:
        # Extension exceptions never become exceptions in asyncio Futures (in
        # particular StopIteration, CancelledError or sys.exit from a builder).
        try:
            require_current()
            return build(require_current)
        except BaseException:
            return None

    while monotonic() < deadline:
        with _lock:
            previous = _pending.get(owner)
            if previous is None:
                try:
                    future = (
                        submit_extension_observation(extension, render)
                        if extension is not None
                        else _builtin.for_owner(owner).submit_observation(render)
                    )
                except Exception:
                    return None
                _pending[owner] = (future, deadline)

                def retire(done: Future[_Payload]) -> None:
                    with _lock:
                        if (active := _pending.get(owner)) is not None and active[0] is done:
                            _pending.pop(owner)

                future.add_done_callback(retire)
                until = deadline
            else:
                future, earlier_deadline = previous
                until = min(deadline, earlier_deadline)
        # Concurrent calls can use the worker in turn while it is responsive.
        # A timed-out observer holds only its own place until it physically exits.
        if until <= monotonic():
            if previous is None:
                future.cancel()
            return None
        waiting = asyncio.wrap_future(future)
        try:
            done, _ = await asyncio.wait({waiting}, timeout=max(0, until - monotonic()))
            if not done:
                return None
            if previous is None:
                return waiting.result() if monotonic() < deadline and current() else None
        except asyncio.CancelledError:
            caller = asyncio.current_task()
            if caller is not None and caller.cancelling():
                raise
            return None
        finally:
            # Cancel only the local observation. Its owner still controls the native
            # call and its slot. Consume exceptions when another call was ahead.
            if waiting.done() and not waiting.cancelled():
                waiting.exception()
            elif not waiting.done():
                if previous is None:
                    future.cancel()  # Discard a queued display; an active worker keeps its slot.
                waiting.add_done_callback(_observe_late)
    return None


def _observe_late(future: asyncio.Future[_Payload]) -> None:
    if not future.cancelled():
        future.exception()
