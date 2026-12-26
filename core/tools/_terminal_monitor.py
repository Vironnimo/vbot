"""Run process samples and settle quiet and idle boundaries for one Terminal."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from core.tools._terminal_vt_types import ScreenObservation
from core.tools.terminal_backend import TerminalAdapter
from core.utils.logging import get_logger

from ._process_wait import wait_or_sleep
from ._terminal_activity import (
    PROCESS_SAMPLE_SECONDS,
    ProcessSample,
    QuietRestart,
    TerminalActivity,
)
from ._terminal_attention import TerminalNotices
from ._terminal_output import TerminalOutput
from ._terminal_state import (
    _CONDITIONS,
    TerminalSessionServices,
)
from ._terminal_stream import TerminalStream
from ._terminal_waits import TerminalWaits
from ._terminal_workers import TerminalWorkers
from .process_tree import TREE_POLL_SECONDS, ProcessTree, sample_process_tree

_LOGGER = get_logger("tools.terminal_manager")


class TerminalMonitor:
    """Drive TerminalActivity from the Session clock, output and process tree."""

    def __init__(
        self,
        terminal_id: str,
        *,
        observer: ProcessTree | None,
        workers: TerminalWorkers,
        activity: TerminalActivity,
        output: TerminalOutput,
        notices: TerminalNotices,
        waits: TerminalWaits,
        stream: TerminalStream,
        services: TerminalSessionServices,
        lock: asyncio.Lock,
        attached: Callable[[], bool],
        observe: Callable[[int], Awaitable[ScreenObservation | None]],
        background: Callable[[Coroutine[Any, Any, None], str], asyncio.Task[None]],
    ) -> None:
        self.terminal_id = terminal_id
        self._observer = observer
        self._workers = workers
        self._activity = activity
        self._output = output
        self._notices = notices
        self._waits = waits
        self._stream = stream
        self._services = services
        self._lock = lock
        self._attached = attached
        self._observe_unchanged = observe
        self._background = background
        self._quiet_pending = False
        self._settle_task: asyncio.Task[None] | None = None
        self._sample_task: asyncio.Task[None] | None = None
        self.settles = 0
        self._finishing = False

    @property
    def tasks(self) -> tuple[asyncio.Task[None] | None, asyncio.Task[None] | None]:
        return self._settle_task, self._sample_task

    def cancel(self) -> None:
        for task in self.tasks:
            _cancel_task(task)

    def finish(self) -> None:
        self._finishing = True
        self.cancel()

    def close(self) -> None:
        observer, self._observer = self._observer, None
        if observer is not None:
            with contextlib.suppress(Exception):
                observer.close()

    def screen_replaced(self) -> None:
        settle = self._settle_task
        if not self._finishing and (settle is None or settle.done()):
            # The quiet boundary the screen missed while it was behind.
            generation = self._activity.generation
            self._settle_task = self._background(
                self._settle_after_quiet(generation), f"settle:{generation}"
            )

    def restart(self, restart: QuietRestart) -> None:
        if self._finishing:
            return
        if restart.supersede_delivery:
            self._notices.cancel()
        _cancel_task(self._settle_task)
        generation = restart.generation
        self._quiet_pending = True
        self._settle_task = self._background(
            self._settle_after_quiet(generation), f"settle:{generation}"
        )
        sampler = self._sample_task
        if (
            self._observer is not None
            and self._activity.cycle_open
            and (sampler is None or sampler.done())
        ):
            self._sample_task = self._background(self._sample_cycle(), "sample")

    async def _settle_after_quiet(self, generation: int) -> None:
        """Run the quiet boundary of one activity generation, then its idle boundary
        when the program declared or showed the end of its work, or else at the
        latest at the fallback (``TerminalActivity``)."""
        services = self._services
        try:
            await services.sleep(self._activity.settle_delay(services.monotonic()))
            async with self._lock:
                observation = await self._observe_unchanged(generation)
                if observation is None:
                    return
                previous = self._activity.state
                settled = self._activity.settle(
                    generation,
                    observation,
                    attached=self._attached(),
                    seen=self._screen_seen(),
                )
                if settled is None:
                    return
                if self._activity.state != previous:
                    self._stream.publish_state()
                self._quiet_pending = False
                self.settles += 1
                self._waits.signal_change()
                if (observation.screen or observation.ansi_prefix) and not self._waits.screen_shown:
                    # The first visible output can arrive during a resize.
                    self._waits.screen_shown = True
                    self._waits.signal_change()
                if settled == "activity":
                    self._waits.quiet_boundaries += 1
                    self._waits.signal_change()
                if settled == "repaint" or await self._settle_idle(generation, observation):
                    return
            # Process samples can end the cycle earlier; without them, nothing
            # but the fallback can.
            fallback_at = self._activity.fallback_at(generation)
            if fallback_at is None:
                return
            await services.sleep(max(0.0, fallback_at - services.monotonic()))
            async with self._lock:
                observation = await self._observe_unchanged(generation)
                if observation is not None:
                    await self._settle_idle(generation, observation)
        except asyncio.CancelledError:
            return

    async def _sample_cycle(self) -> None:
        """Sample the program's processes while a cycle of work runs; once its output
        is quiet, each sample can end the cycle."""
        services = self._services
        try:
            while True:
                await services.sleep(PROCESS_SAMPLE_SECONDS)
                sample = await self.process_sample()
                async with self._lock:
                    activity = self._activity
                    if self._activity.finished or not activity.cycle_open:
                        return
                    now = services.monotonic()
                    if sample is not None:
                        activity.sample(now, sample)
                    # Only the quiet timer records the first visible screen
                    # and wakes reply/resize waiters. A sample at the same
                    # deadline must not retire that cycle before the timer.
                    if self._quiet_pending or not activity.quiet(now):
                        continue
                    generation = activity.generation
                    observation = await self._observe_unchanged(generation)
                    if observation is not None and await self._settle_idle(generation, observation):
                        return
        except asyncio.CancelledError:
            return

    def _screen_seen(self) -> bool:
        observed = self._output.observed
        return observed is not None and observed.screen_revision == self._output.revision

    async def _settle_idle(self, generation: int, observation: ScreenObservation) -> bool:
        """End the cycle of *generation* if its program is idle; the lock is held.

        Records and delivers the idle screen when the Agent has not seen it.
        """
        reason = self._activity.idle_reason_at(generation, self._services.monotonic())
        if reason is None:
            return False
        update = await self._notices.prepare_update(running=True)
        effect = self._activity.idle(
            generation,
            reason,
            observation.signature,
            seen=self._screen_seen(),
            blank=not (observation.screen or observation.ansi_prefix),
        )
        if effect is None:
            return False
        if effect.record:
            self._notices.set(
                kind="idle",
                summary="The program is idle.",
                details={"screen_revision": self._output.revision, "reason": effect.reason},
                deliver=effect.deliver,
                observation=observation,
                update=update,
            )
        else:
            self._stream.publish_state()
            self._waits.signal_change()
        return True

    async def process_sample(self) -> ProcessSample | None:
        """The program's processes now; None without a process tree or when it failed."""
        tree = self._observer
        if tree is None:
            return None
        key = (self.terminal_id, "process_sample")
        try:
            sample = await self._workers.query(sample_process_tree, tree)
        except Exception:
            if _CONDITIONS.started(key):
                _LOGGER.warning(
                    "Terminal process sampling failed; its activity relies on output and "
                    "declared signals (terminal=%s)",
                    self.terminal_id,
                    exc_info=True,
                )
            return None
        if _CONDITIONS.ended(key):
            _LOGGER.info("Terminal process sampling recovered (terminal=%s)", self.terminal_id)
        return ProcessSample(*sample)

    async def await_end(self, adapter: TerminalAdapter, killed: asyncio.Event) -> None:
        """Wait until the Session's process has ended, or vBot killed it.

        Output has ended or can no longer be read, so the process is polled
        until it exits.
        """
        while not killed.is_set():
            if await self._processes_ended(adapter):
                return
            await wait_or_sleep(killed, TREE_POLL_SECONDS, self._services.sleep)

    async def _processes_ended(self, adapter: TerminalAdapter) -> bool:
        """Whether the Session's process has ended; False while that is unknown."""
        key = (self.terminal_id, "end_check")
        try:
            ended = not await self._workers.query(adapter.is_alive)
        except Exception:
            if _CONDITIONS.started(key):
                _LOGGER.warning(
                    "Terminal process check failed; the Session stays live until its "
                    "processes are confirmed ended (terminal=%s)",
                    self.terminal_id,
                    exc_info=True,
                )
            return False
        if _CONDITIONS.ended(key):
            _LOGGER.info("Terminal process check recovered (terminal=%s)", self.terminal_id)
        return ended


def _cancel_task(task: asyncio.Task[Any] | None) -> None:
    if task is not None and task is not asyncio.current_task() and not task.done():
        task.cancel()
