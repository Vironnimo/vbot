"""Wait on a command or Terminal Session's own clock."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable


async def wait_or_sleep(
    event: asyncio.Event, seconds: float, sleep: Callable[[float], Awaitable[None]]
) -> None:
    """Wake on the first signal, draining both waiters even on cancellation."""
    if event.is_set():
        return
    happened = asyncio.ensure_future(event.wait())
    pause = asyncio.ensure_future(sleep(seconds))
    try:
        await asyncio.wait({happened, pause}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for waiter in (happened, pause):
            waiter.cancel()
        await asyncio.gather(happened, pause, return_exceptions=True)
