"""Delayed UI work that must still run if the Event Loop wakes up late."""

from asyncio import sleep
from collections.abc import Awaitable, Callable

from textual.dom import DOMNode
from textual.worker import Worker


def call_after(
    owner: DOMNode, delay: float, callback: Callable[[], Awaitable[None] | None]
) -> Worker[None]:
    """Deliver one callback on the owner's message pump while it is mounted."""

    async def wait() -> None:
        # Textual's one-shot timers can skip an overdue tick altogether.
        await sleep(delay)
        owner.call_next(callback)

    return owner.run_worker(wait, group="delayed-callback", exit_on_error=False)
