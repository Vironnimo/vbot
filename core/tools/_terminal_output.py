"""Terminal rendering, raw output ordering, observations and log replay."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import re
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from pathlib import Path
from typing import Any, BinaryIO

from core.secrets._references import EMPTY_MASKER, SecretMasker
from core.tools._terminal_vt_types import EmulatorUpdate, ScreenObservation
from core.tools.terminal_backend import TerminalAdapter
from core.utils.logging import get_logger
from core.utils.paths import model_path
from core.utils.workers import settle_before_cancelling

from ._terminal_log import TerminalLog, log_workers
from ._terminal_notices import MISSING_OUTPUT_NOTE, _seen_through
from ._terminal_render_host import TerminalScreen
from ._terminal_state import (
    _CONDITIONS,
    TerminalInfo,
    TerminalObservation,
    TerminalSessionServices,
    _attention_data,
)
from ._terminal_updates import TerminalUpdate, TerminalUpdates
from ._terminal_workers import TerminalWorkers, terminal_mask_workers

_READ_CHUNK_CHARS = 4096
_REPLAY_PIECE_BYTES = 1 << 20
_REPLAY_LOCKED_BYTES = 1 << 16
_REDRAW_RETRY_MAX_SECONDS = 5.0
_FINAL_REDRAW_SECONDS = 1.0
_CLEARS_KEPT = 64
_SURROGATE = re.compile("[\ud800-\udfff]")

_LOGGER = get_logger("tools.terminal_manager")


class TerminalOutput:
    """Own the rendered screen, raw log and recoverable observation history."""

    def __init__(
        self,
        terminal_id: str,
        screen: TerminalScreen,
        log: TerminalLog,
        *,
        lock: asyncio.Lock,
        services: TerminalSessionServices,
        finished: Callable[[], bool],
        background: Callable[[Coroutine[Any, Any, None], str], asyncio.Task[None]],
        replaced: Callable[[EmulatorUpdate | None, int | None], Awaitable[None]],
    ) -> None:
        self.terminal_id = terminal_id
        self.screen = screen
        self.log = log
        self._lock = lock
        # Order incoming frames with the native resize that determines their geometry.
        self.geometry_lock = asyncio.Lock()
        self._services = services
        self._finished = finished
        self._background = background
        self._replaced = replaced
        self.failure: Exception | None = None
        self.read_failure: Exception | None = None
        self.current = True
        self._first_size = (screen.columns, screen.rows)
        self.resizes: list[tuple[int, int, int]] = []
        self.input_offset: int | None = None
        self._missed_from = 0
        self.redraw_task: asyncio.Task[None] | None = None
        self.updates = TerminalUpdates()
        self.delivered_offset = 0
        self.attachment_generation = 0
        # Quiet boundaries already have this information. Most Agent calls that
        # return output finish at one, so no second render is needed for their receipt.
        self.last_view: tuple[str, int] | None = None
        self.observed: TerminalObservation | None = None
        self.seen_line: int | None = None
        self.clear_count = 0
        self._clears: deque[tuple[int, int]] = deque(maxlen=_CLEARS_KEPT)
        self.revision = 0
        self.resize_count = 0

    async def append(
        self, received: str, *, alternate: bool, publish: Callable[[str], None]
    ) -> EmulatorUpdate | None:
        data, text = _output_forms(received)
        offset = self.log.size
        if await self.log.append(data):
            self.log.end_line = await self.output_line(alternate=alternate)
        self.last_view = None
        self.updates.append(text)
        publish(text)
        return await self.render(text, offset)

    async def _replace_screen(self, replay: _LogReplay) -> None:
        self.last_view = None
        old, self.screen = self.screen, replay.screen
        old.close()
        self.failure = None
        self.current = True
        await self._replaced(replay.update, replay.cleared_line)

    def new_attachment(self) -> None:
        self.attachment_generation += 1
        self.delivered_offset = self.updates.end
        self.observed = None
        self.seen_line = None

    def acknowledge_update(self, end: int, generation: int) -> None:
        if generation == self.attachment_generation:
            self.delivered_offset = max(self.delivered_offset, end)

    async def read_update(
        self,
        *,
        running: bool,
        limit: int | None,
        capture_keys: bool = False,
        end: int | None = None,
        masker: SecretMasker | None = None,
    ) -> TerminalUpdate:
        # Pin the right edge of this result. An acknowledgement can arrive
        # while the worker protects it, including during a completion filter.
        # A supplied masker is revalidated by the caller with the full snapshot.
        end = self.updates.end if end is None else end
        generation = self.attachment_generation
        for _ in range(3):
            start = self.delivered_offset
            if start >= end:
                return TerminalUpdate(text="", start=start, end=start, omitted=False)
            protection = masker if masker is not None else self._services.masker or EMPTY_MASKER
            result = await terminal_mask_workers.run(
                self.updates.read,
                start,
                masker=protection,
                running=running,
                limit=limit,
                capture_keys=capture_keys,
                end=end,
            )
            if generation != self.attachment_generation or (
                self.delivered_offset == start
                and (
                    masker is not None
                    or protection.same_terminal_protection(self._services.masker or EMPTY_MASKER)
                )
            ):
                return result
        # A continuously changing policy cannot safely advance the output cursor.
        start = self.delivered_offset
        return TerminalUpdate(text="", start=start, end=start, omitted=True)

    def remember_view(self, view: ScreenObservation, *, alternate: bool) -> None:
        self.last_view = (view.signature, _seen_through(view, alternate=alternate))

    def acknowledge(self, observation: TerminalObservation) -> bool:
        self.acknowledge_update(observation.output_end, observation.attachment_generation)
        self.saw_lines(observation.seen_line, observation.clears)
        observed = self.observed
        if observed is None or (
            observation.resize_count,
            observation.screen_revision,
            observation.output_end,
        ) >= (
            observed.resize_count,
            observed.screen_revision,
            observed.output_end,
        ):
            self.observed = observation
            return True
        return False

    async def read(
        self,
        adapter: TerminalAdapter,
        workers: TerminalWorkers,
        consume: Callable[[str], Awaitable[None]],
    ) -> None:
        """Read and render output until it ends or the program has ended.

        An unexpected failure ends only the reading: it becomes the Session's
        failure, and the program keeps running until it ends or is stopped.
        """
        try:
            while True:
                try:
                    text = await workers.read(adapter.read, _READ_CHUNK_CHARS)
                except TimeoutError:
                    if not await workers.query(adapter.is_alive):
                        return
                    continue
                if text:
                    async with self.geometry_lock, self._lock:
                        # Once received, the chunk owns its append, publication
                        # and rendering together. Shutdown drains that unit
                        # before it releases the Session lock.
                        await settle_before_cancelling(consume(text))
        except EOFError:
            # Output ended (POSIX: every holder of the terminal closed it).
            return
        except Exception as error:
            self.read_failure = error
            _LOGGER.error(
                "Terminal output reading failed; the program keeps running until it ends "
                "or is stopped (terminal=%s)",
                self.terminal_id,
                exc_info=True,
            )

    async def snapshot(
        self,
        info: TerminalInfo,
        idle_reason: str | None,
        *,
        lines: int,
        start_line: int | None,
        incomplete_output: bool,
        generation: int,
        masker: SecretMasker,
        incremental: bool = False,
        update_limit: int | None = None,
    ) -> dict[str, Any]:
        """Return protected new PTY output or an explicit screen/history observation.

        ``screen`` includes inline ANSI rendition, ``cursor`` is the visible
        cursor's row and column (``ScreenObservation``); ``seen_line`` is the
        history line above which the attached Agent has seen every line (None
        before it saw any screen). ``log_file`` names the output log, and
        ``log_complete`` says whether it holds all output, and
        ``log_end_line`` the first history line it lacks when known. ``screen_behind``
        is the rendering error while the screen misses output.
        """
        stream_end = self.updates.end
        can_acknowledge = incremental or (self.current and self.failure is None)
        signature = None
        seen_line = self.seen_line or 0
        display: dict[str, Any]
        if incremental:
            update = await self.read_update(
                running=not info.finished,
                limit=update_limit,
                capture_keys=True,
                masker=masker,
            )
            display = {"update": update}
            end = update.end
            last = self.last_view
            if end == stream_end and not update.omitted:
                if last is not None:
                    signature, seen_line = last
                elif update.text and self.current:
                    # No quiet boundary yet. Only the extent of the drawn rows
                    # is needed for history receipts, never the screen itself.
                    try:
                        extent = await self.screen.page(start_line=None, limit=0, masker=masker)
                    except Exception:
                        # Raw program output is available even with a broken renderer.
                        pass
                    else:
                        seen_line = extent[
                            "screen_start_line" if info.alternate_screen else "total_lines"
                        ]
        else:
            view = await self.screen.observe(masker, running=not info.finished, capture_keys=True)
            if lines:
                page = await self.screen.page(
                    start_line=start_line,
                    limit=lines,
                    masker=masker,
                    running=not info.finished,
                    capture_keys=True,
                )
            else:
                page = {
                    "text": "",
                    "first_line": view.first_line,
                    "start_line": view.screen_start_line,
                    "end_line": view.screen_start_line,
                    "screen_start_line": view.screen_start_line,
                    "total_lines": view.screen_start_line
                    + (view.screen.count("\n") + 1 if view.screen else 0),
                }
            display = {
                "screen": view.ansi_prefix + view.cursor_ansi + view.screen,
                "cursor": view.cursor,
                "scrollback": page,
            }
            signature = view.signature
            seen_line = _seen_through(view, alternate=info.alternate_screen)
            # A status describes what has already rendered. A CSI or Secret
            # prefix pending at its right edge still belongs to the next update.
            end = (
                stream_end
                if not can_acknowledge or self.delivered_offset >= stream_end
                else await terminal_mask_workers.run(
                    self.updates.baseline,
                    masker=masker,
                    running=not info.finished,
                    end=stream_end,
                )
            )
        data: dict[str, Any] = {
            "terminal_id": self.terminal_id,
            "computer_id": info.computer_id,
            "computer_name": info.computer_name,
            "computer_online": info.computer_online,
            "state": info.state,
            "command": info.command,
            "title": info.title,
            "arguments": list(info.arguments),
            "workdir": model_path(info.cwd),
            "exit_code": info.exit_code,
            "started_at": info.started_at.isoformat(),
            "finished_at": info.finished_at.isoformat() if info.finished_at else None,
            "columns": info.columns,
            "rows": info.rows,
            "screen_revision": info.screen_revision,
            "attention_revision": info.attention_revision,
            "alternate_screen": info.alternate_screen,
            **display,
            "attention": _attention_data(info.attention),
            "log_file": self.log_file(),
            "log_complete": not self.log.failed,
            "log_end_line": self.log.end_line,
            "screen_behind": None if self.failure is None else str(self.failure),
            "seen_line": self.seen_line,
            "idle_reason": idle_reason,
            "observation": TerminalObservation(
                info.screen_revision,
                self.resize_count,
                info.columns,
                info.rows,
                signature,
                seen_line,
                self.clear_count,
                end,
                generation,
            )
            if can_acknowledge
            else None,
        }
        observed = self.observed
        if observed is not None and observed.resize_count < self.resize_count:
            data["size_change"] = {
                "previous_columns": observed.columns,
                "previous_rows": observed.rows,
                "notice": (
                    f"Resized from {observed.columns}x{observed.rows} to "
                    f"{info.columns}x{info.rows}."
                ),
            }
        data["call_name"] = info.call_name
        if info.launch_pending:
            data["launch_pending"] = True
            data["note"] = (
                "The Desktop has not confirmed this terminal's launch. Reconnect if needed; "
                "this terminal will recover "
                "by checking the same process, without starting another one."
            )
        elif incomplete_output:
            data["note"] = "Some output may be missing." if incremental else MISSING_OUTPUT_NOTE
        data["program"] = info.program
        data["stopped"] = info.stopped
        return data

    def saw_lines(self, line: int, clears: int) -> None:
        """The attached Agent has now seen every history line above *line* of a
        screen shown after *clears* clears.

        A later clear erased that screen from its first line on, so the lines
        drawn there since are new to the Agent (code review R8: a late
        acknowledgement undid a clear). When those clears are no longer
        recorded, what the Agent saw stays as it was.
        """
        if clears < self.clear_count:
            later = [cleared for count, cleared in self._clears if count > clears]
            if len(later) < self.clear_count - clears:
                return
            line = min(line, *later)
        self.seen_line = max(self.seen_line or 0, line)

    def cleared(self, line: int) -> None:
        """A clear erased the screen from history line *line* on: the Agent has
        not seen the lines drawn there next, although they get the same numbers."""
        self.clear_count += 1
        self._clears.append((self.clear_count, line))
        if self.seen_line is not None:
            self.seen_line = min(self.seen_line, line)

    def log_file(self) -> str | None:
        """The output log a result can name; ``_log_failed`` says it ends early."""
        if self.log.path is None:
            return None
        return model_path(self.log.path)

    async def output_line(self, *, alternate: bool) -> int | None:
        """The history line the next output goes to: the cursor's line, also
        while the program hides the cursor; None when the screen cannot tell,
        as while it misses output.

        A full-screen view keeps no history, so the primary screen's lines
        before it are complete.
        """
        if self.failure is not None:
            return None
        try:
            observation = await self.screen.observe()
        except Exception:
            return None
        if alternate:
            return observation.screen_start_line
        return observation.cursor_line

    async def render(self, text: str, offset: int) -> EmulatorUpdate | None:
        """Feed *text*, the output from log offset *offset* on, to the screen;
        None when the screen does not show it.

        Once drawing failed, the screen misses output, and results say so. A
        screen drawn anew from the log replaces it (``_redraw_screen``), which
        replays the log, so the output goes only there meanwhile. Without a
        complete log, the screen goes on with the new output; it lacks the
        output it missed until the program ends.
        """
        if self.failure is not None and self.redrawable():
            self._start_redraw()
            return None
        try:
            update = await self.screen.feed(text)
        except Exception as error:
            self.render_failed(error, offset)
            return None
        self.current = True
        if update.skipped and _CONDITIONS.started((self.terminal_id, "skipped")):
            # A sequence the screen could not apply; it goes on with the rest.
            _LOGGER.warning(
                "Terminal screen skipped %d operations it could not apply (terminal=%s): %s",
                update.skipped,
                self.terminal_id,
                update.skipped_error,
            )
        return update

    def render_failed(self, error: Exception, missed_from: int) -> None:
        """The screen missed the output from log offset *missed_from* on, or
        cannot be used; with a complete log, a screen drawn anew replaces it."""
        self.current = False
        if self.failure is None:
            self.failure = error
            self._missed_from = missed_from
            if _CONDITIONS.started((self.terminal_id, "render")):
                _LOGGER.warning(
                    "Terminal screen rendering failed; the program keeps running and its "
                    "screen falls behind its output (terminal=%s)",
                    self.terminal_id,
                    exc_info=error,
                )
        if self.redrawable():
            self._start_redraw()

    async def mark_input(self) -> None:
        """Mark the screen at the Agent's input; a screen drawn anew replays the mark."""
        if not self.current:
            return
        try:
            await self.screen.mark_input()
        except Exception as error:
            self.render_failed(error, self.log.size)

    def redrawable(self) -> bool:
        """The log holds every byte of output, so a new screen can replay it."""
        return self.log.complete

    def _start_redraw(self) -> None:
        task = self.redraw_task
        if task is None or task.done():
            self.redraw_task = self._background(self._redraw_screen(), "redraw")

    async def _redraw_screen(self) -> None:
        """Replace the screen that missed output with one drawn anew from the log;
        a failed attempt is tried again later while the Session runs."""
        services = self._services
        failures = 0
        while self.failure is not None and self.redrawable() and not self._finished():
            try:
                if await self._redraw_once():
                    return
            except Exception:
                _LOGGER.warning(
                    "Terminal screen could not be drawn anew from its log (terminal=%s)",
                    self.terminal_id,
                    exc_info=failures == 0,
                )
            failures += 1
            delay = services.activity_quiet_seconds * 2 ** min(failures, 10)
            await services.sleep(min(delay, _REDRAW_RETRY_MAX_SECONDS))

    async def _redraw_once(self) -> bool:
        """Draw a new screen from the log and put it in place of the screen;
        False when a redraw is no longer needed or possible.

        The log holds every byte of output, and the resizes and the last input
        are recorded at log offsets, so the new screen reaches the state the
        screen would have had without the failure. Output, input and resizes
        go on meanwhile: the replay follows them through the log, and finishes
        under the lock once little is left, so nothing comes between it and
        the swap.
        """
        path = self.log.path
        if path is None:
            return False
        columns, rows = self._first_size
        screen = await self._services.open_screen(columns, rows)
        replay = _LogReplay(screen, path, missed_from=self._missed_from)
        try:
            while True:
                async with self._lock:
                    if self.failure is None or not self.redrawable() or self._finished():
                        screen.close()
                        return False
                    end = self.log.size
                    resizes = tuple(self.resizes)
                    input_offset = self.input_offset
                    if end - replay.offset <= _REPLAY_LOCKED_BYTES:
                        await replay.run(end, resizes, input_offset)
                        await replay.finish()
                        await self._replace_screen(replay)
                        return True
                await replay.run(end, resizes, input_offset)
        except BaseException:
            screen.close()
            raise
        finally:
            replay.close()

    async def final_redraw(self) -> None:
        """Before the end is recorded, draw the final screen anew from the log."""
        task = self.redraw_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        try:
            await asyncio.wait_for(self._redraw_once(), _FINAL_REDRAW_SECONDS)
        except Exception:
            _LOGGER.warning(
                "The final screen of terminal=%s could not be drawn anew from its log",
                self.terminal_id,
                exc_info=True,
            )


def _output_forms(received: str) -> tuple[bytes, str]:
    """The bytes the terminal received for one chunk of output, and its text.

    The log keeps the bytes as they came; the screen and viewers show U+FFFD
    for a byte that was no UTF-8.
    """
    if received.isascii():
        return received.encode("ascii"), received
    try:
        data = received.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        data = received.encode("utf-8", "surrogatepass")
    return data, _SURROGATE.sub("\ufffd", received)


class _LogReplay:
    """Draws a new screen from a Session's output log, piece by piece."""

    def __init__(self, screen: TerminalScreen, path: Path, *, missed_from: int) -> None:
        self.screen = screen
        self._path = path
        self._file: BinaryIO | None = None
        self._decoder = codecs.getincrementaldecoder("utf-8")("surrogateescape")
        self._missed_from = missed_from
        # The log offset replayed up to, and how many resizes were applied.
        self.offset = 0
        self._resized = 0
        self._marked: int | None = None
        # The update of the last output replayed, and the first line a clear
        # erased in the output the old screen missed.
        self.update: EmulatorUpdate | None = None
        self.cleared_line: int | None = None

    async def run(
        self, end: int, resizes: Sequence[tuple[int, int, int]], input_offset: int | None
    ) -> None:
        """Replay the log up to offset *end*, with each resize and the input mark
        where they happened."""
        while True:
            while self._resized < len(resizes) and resizes[self._resized][0] <= self.offset:
                _at, columns, rows = resizes[self._resized]
                await self.screen.resize(columns, rows)
                self._resized += 1
            if (
                input_offset is not None
                and input_offset <= self.offset
                and self._marked != input_offset
            ):
                await self.screen.mark_input()
                self._marked = input_offset
            if self.offset >= end:
                return
            stop = min(end, self.offset + _REPLAY_PIECE_BYTES)
            upcoming = resizes[self._resized][0] if self._resized < len(resizes) else None
            for boundary in (upcoming, input_offset, self._missed_from):
                if boundary is not None and self.offset < boundary < stop:
                    stop = boundary
            data = await log_workers.for_owner(self._path).run(
                self._read, self.offset, stop - self.offset
            )
            if len(data) != stop - self.offset:
                raise OSError(f"the log ends at byte {self.offset + len(data)}, before byte {stop}")
            missed = self.offset >= self._missed_from
            self.offset = stop
            text = _SURROGATE.sub("\ufffd", self._decoder.decode(data))
            if not text:
                continue
            update = await self.screen.feed(text)
            self.update = update
            cleared = update.cleared_line
            if missed and cleared is not None:
                self.cleared_line = (
                    cleared if self.cleared_line is None else min(self.cleared_line, cleared)
                )

    def _read(self, offset: int, size: int) -> bytes:
        if self._file is None:
            self._file = self._path.open("rb")
        self._file.seek(offset)
        return self._file.read(size)

    async def finish(self) -> None:
        """Render any incomplete UTF-8 tail before handing the screen over.

        Piece boundaries keep decoder state; only the final swap ends replay.
        The raw log keeps these bytes, and the screen shows replacement
        characters just as it does for undecodable live output.
        """
        text = _SURROGATE.sub("\ufffd", self._decoder.decode(b"", final=True))
        if text:
            self.update = await self.screen.feed(text)

    def close(self) -> None:
        """Close the log; the screen stays open."""
        if self._file is not None:
            with contextlib.suppress(OSError):
                self._file.close()
            self._file = None
