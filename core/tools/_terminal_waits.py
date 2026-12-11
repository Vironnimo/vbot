"""Terminal observation waits on the Session clock."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import regex

    from core.secrets.agent_secrets import SecretMasker

from core.utils.workers import BoundedWorkerPool

from ._terminal_activity import (
    TerminalActivity,
)
from ._terminal_attention import TerminalNotices
from ._terminal_output import TerminalOutput
from ._terminal_state import (
    TerminalSessionServices,
    WaitEnded,
)

_PATTERN_WORKER = BoundedWorkerPool(name="terminal_pattern", max_workers=2)
_PATTERN_SECONDS = 0.05
# The matcher reads e.g. a{e} as fuzzy matching, whereas Python reads
# literal braces. Preserve escapes, Unicode names and numeric repeats.
_BRACES = re.compile(r"\\N\{[^{}]*\}|\\.|(\{)(?!(?:[0-9]+|[0-9]*,[0-9]*)\})", re.DOTALL)


async def prepare_pattern(raw: str, flags: int) -> tuple[re.Pattern[str], str | None]:
    """Validate both parsers off the Event Loop before any associated input is sent."""

    def prepare() -> tuple[re.Pattern[str], str | None]:
        import regex

        problem = None
        try:
            pattern = re.compile(raw, flags)
        except (re.error, OverflowError, RecursionError) as error:
            problem = str(error)
            pattern = re.compile(re.escape(raw), flags)
        try:
            _matcher(pattern)
        except (regex.error, ValueError, OverflowError, RecursionError) as error:
            raise ValueError("Unsupported terminal pattern") from error
        return pattern, problem

    return await _PATTERN_WORKER.run(prepare)


def _matcher(pattern: re.Pattern[str]) -> regex.Pattern[str]:
    # regex releases the GIL and bounds the whole search. It cannot load in
    # subinterpreters, so the renderer only supplies the immutable text.
    import regex

    flags = regex.VERSION0
    for source, target in (
        (re.ASCII, regex.ASCII),
        (re.IGNORECASE, regex.IGNORECASE),
        (re.MULTILINE, regex.MULTILINE),
        (re.DOTALL, regex.DOTALL),
        (re.VERBOSE, regex.VERBOSE),
        (re.UNICODE, regex.UNICODE),
        (re.DEBUG, regex.DEBUG),
    ):
        if pattern.flags & source:
            flags |= target
    expression = pattern.pattern
    if "{" in expression:
        expression = _BRACES.sub(lambda token: r"\{" if token[1] else token[0], expression)
    return regex.compile(expression, flags=flags)


def _matching_line(
    pattern: re.Pattern[str], text: str, masker: SecretMasker | None, open_end: bool
) -> tuple[str | None, bool]:
    try:
        match = _matcher(pattern).search(text, concurrent=True, timeout=_PATTERN_SECONDS)
    except TimeoutError, RecursionError, OverflowError:
        return None, True
    if match is None:
        return None, False
    start = text.rfind("\n", 0, match.start()) + 1
    end = text.find("\n", match.start())
    end = len(text) if end < 0 else end
    if masker and open_end:
        end = min(end, masker.growing_boundary(text))
    return (masker.guard_slice(text, start, end) if masker else text[start:end]), False


class TerminalWaits:
    """Observe screen/activity changes without consuming the Agent's durable view."""

    def __init__(
        self,
        output: TerminalOutput,
        notices: TerminalNotices,
        activity: TerminalActivity,
        services: TerminalSessionServices,
        lock: asyncio.Lock,
    ) -> None:
        self._lock = lock
        self._output = output
        self._notices = notices
        self._activity = activity
        self._services = services
        self.change = asyncio.Event()
        self.quiet_boundaries = 0
        self.screen_shown = False

    async def wait_or_sleep(self, event: asyncio.Event, seconds: float) -> None:
        """Wait until *event* is set or *seconds* pass on the session clock."""
        if event.is_set():
            return
        happened = asyncio.ensure_future(event.wait())
        pause = asyncio.ensure_future(self._services.sleep(seconds))
        try:
            await asyncio.wait({happened, pause}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in (happened, pause):
                waiter.cancel()
            await asyncio.gather(happened, pause, return_exceptions=True)

    async def wait_for_program(
        self,
        *,
        deadline: float,
        pattern: re.Pattern[str] | None,
        after_revision: int,
        on_match: Callable[[str], None] | None = None,
    ) -> WaitEnded:
        """Wait until the program exits, its output matches *pattern*, it goes idle
        showing a new screen, or *deadline* (a ``monotonic`` time) passes.

        Output printed before the call counts for *pattern*, except output
        before the Agent's last input and that input's echo. The program went
        idle when an ``idle`` attention above *after_revision* exists; with
        *pattern* that does not end the wait. *on_match* receives the line
        where the match starts.
        """
        services = self._services
        match_from: int | None = None
        while True:
            change = self.change
            if self._activity.finished:
                return "exited"
            if pattern is not None:
                matched, match_from, exhausted = await self._output_matches(pattern, match_from)
                if exhausted:
                    return "pattern_timeout"
                if matched is not None:
                    if on_match is not None:
                        on_match(matched)
                    return "matched"
            attention = self._notices.current
            if (
                pattern is None
                and attention is not None
                and attention.kind == "idle"
                and attention.revision > after_revision
            ):
                return "idle"
            now = services.monotonic()
            if now >= deadline:
                return "timeout"
            await self.wait_or_sleep(change, deadline - now)

    async def wait_for_reply(self, *, deadline: float, after_quiet: int | None) -> WaitEnded:
        """Wait until the output pauses after input, the program exits, or *deadline* passes.

        *after_quiet* is the ``quiet_boundaries`` count the input reported:
        the output paused once a quiet boundary follows it. With closed input
        only exit or the deadline ends the wait, so final output can drain.
        """
        while True:
            change = self.change
            if self._activity.finished:
                return "exited"
            if after_quiet is not None and self.quiet_boundaries > after_quiet:
                return "quiet"
            now = self._services.monotonic()
            if now >= deadline:
                return "timeout"
            await self.wait_or_sleep(change, deadline - now)

    async def wait_started(self, *, deadline: float) -> None:
        """Wait until an Agent start shows its first screen, at the latest *deadline*.

        The first screen shows once the program printed something visible
        and its output then paused for the quiet period (the start-up's quiet
        boundary, where its idle boundary is decided too), or once the
        program ended. A terminal's own set-up sequences draw nothing, so
        they show no first screen.
        """
        services = self._services
        while not self._activity.finished and not self.screen_shown:
            change = self.change
            now = services.monotonic()
            if now >= deadline:
                return
            await self.wait_or_sleep(change, deadline - now)

    async def _output_matches(
        self, pattern: re.Pattern[str], from_line: int | None
    ) -> tuple[str | None, int | None, bool]:
        """The line where a match in the output from *from_line* on starts, or None;
        also the line to check from next.

        Without *from_line*, output printed before the wait counts, except
        output before the Agent's last input and its echo. Lines above the
        screen no longer change, so a later check starts at the logical line
        just above the screen (a match can span two lines).
        """
        async with self._lock:
            if not self._output.current:
                return None, None, False
            try:
                found = await self._output.screen.pattern_text(start_line=from_line)
            except Exception as error:
                self._output.render_failed(error, self._output.log.size)
                return None, None, False
        matched, exhausted = await _PATTERN_WORKER.run(
            _matching_line, pattern, found["text"], self._services.masker, bool(found["open_end"])
        )
        return matched, int(found["next_line"]), exhausted

    def signal_change(self) -> None:
        """Wake every waiter: output, input, attention or the program's end changed."""
        self.change.set()
        self.change = asyncio.Event()
