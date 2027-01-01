"""A command's output on the Event Loop: its log file, transcript and newest lines.

Every byte the command writes is appended to its log file unchanged, as it
arrives (``CommandLog``). Writes, close and lease completion run through the
blocking runner, off the Event Loop, in that order.

Cleaning the output costs CPU time in proportion to what the command prints
(``_command_cleaning``). Each command's ``OutputCleaner`` therefore runs on a
worker of the manager's output host, a subinterpreter with its own GIL
(``_interpreter_host``). ``CommandOutput`` hands the cleaner one chunk at a
time and follows its bounded lines (``OutputLines``): the first lines, the
newest ones, the line count and the line still being written. The transcript
and the newest lines are read from them, without waiting for the worker. When
cleaning fails, the lines go on with the output decoded but not cleaned.

Commands share their host's workers; the reader of a command reads the next
chunk only once the previous one is written and cleaned, so a command that
prints heavily has one chunk at a time in its worker's queue and delays another
command by at most that chunk. Terminal screens render on their own host's
workers.

After an unexpected stop of vBot, restart recovery rebuilds the transcript of a
command that was still running from its log file the same way (``read_log``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import stat
import sys
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.sessions import SessionAddress
from core.storage.temp_files import TemporaryFileLease, TemporaryFileManager, artifact_owner
from core.utils.file_status import is_link_status
from core.utils.workers import settle_before_cancelling

from ._command_cleaning import OutputCleaner, OutputLines
from ._command_decoding import CommandOutputDecoder, DecoderState
from ._command_types import (
    COMMAND_HEAD_CHARS,
    COMMAND_RECENT_LINES,
    COMMAND_TAIL_CHARS,
    COMMAND_TEMPORARY_CATEGORY,
    CommandTranscript,
    LogLoss,
)
from ._interpreter_host import DEFAULT_WORKERS, HostedObject, InterpreterHost

# For ordinary large logs clean only two windows: cleaning runs at about
# 28 MB/s (2026-10-16). Fall back to streaming the whole file through the live
# cleaner when the encoding or a line crossing a window needs more context.
_RECOVERY_HEAD_BYTES = 256 * 1024
_RECOVERY_TAIL_BYTES = 4 * 1024 * 1024
_RECOVERY_CHUNK_BYTES = 64 * 1024


def command_output_host(*, workers: int = DEFAULT_WORKERS) -> InterpreterHost:
    """A host that cleans commands' output on subinterpreter workers."""
    return InterpreterHost(
        (CommandOutputDecoder.__module__, OutputCleaner.__module__),
        name="command output",
        workers=workers,
    )


class CommandLog:
    """A command's log file: every output byte, appended unchanged as it arrives.

    Owns the file descriptor *fd*; writes run through *run_blocking*, off the
    Event Loop. A failing write closes the file (``error``), and the output
    goes on without it; the file keeps what was written before.
    """

    def __init__(
        self, lease: TemporaryFileLease, fd: int, run_blocking: Callable[..., Awaitable[Any]]
    ) -> None:
        self._lease = lease
        self._fd: int | None = fd
        self._run_blocking: Callable[..., Awaitable[Any]] | None = run_blocking
        self._writing: asyncio.Task[None] | None = None
        self._closing: asyncio.Task[None] | None = None
        self._kept_bytes = 0
        self._kept_lines = 0
        self.error: BaseException | None = None

    @property
    def loss(self) -> LogLoss | None:
        """What the file misses once writing it failed; None while it holds every byte."""
        if self.error is None:
            return None
        return LogLoss(self.error, kept_bytes=self._kept_bytes, kept_lines=self._kept_lines)

    async def write(self, data: bytes) -> None:
        """Append *data*; returns once it is written or writing failed."""
        fd = self._fd
        if fd is None or self._closing is not None:
            return
        writing = asyncio.create_task(self._write(fd, data))
        self._writing = writing
        # A cancelled reader leaves the write running; aclose waits for it.
        await asyncio.shield(writing)

    async def _write(self, fd: int, data: bytes) -> None:
        assert self._run_blocking is not None
        try:
            written, error = await self._run_blocking(_write_all, fd, data)
            self._kept_bytes += written
            self._kept_lines += data.count(b"\n", 0, written)
            if error is not None:
                raise error
        except Exception as error:
            self.error = error
            await self._run_blocking(self._close_file)

    async def aclose(self) -> None:
        """Shutdown and the supervisor can race. Both wait for the same release."""
        self.close()
        assert self._closing is not None
        await settle_before_cancelling(self._closing)

    async def _finish(self) -> None:
        try:
            if self._writing is not None:
                await self._writing
        finally:
            if self._run_blocking is not None:
                await self._run_blocking(self._release)

    def close(self) -> None:
        """Schedule release after the last write; block only without an Event Loop."""
        # Loop shutdown can cancel _finish before its first step. A later
        # synchronous close must still release the file and lease in that case.
        if self._closing is not None and (not self._closing.done() or self._run_blocking is None):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            if self._writing is not None and not self._writing.done():
                self._writing.add_done_callback(lambda _: self.close())
            else:
                self._release()
        else:
            self._closing = loop.create_task(self._finish())

    def _release(self) -> None:
        self._close_file()
        self._lease.finish()
        self._run_blocking = None

    def _close_file(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


def _write_all(fd: int, data: bytes) -> tuple[int, Exception | None]:
    """Write *data*: the bytes written, and the error that stopped the write, if any."""
    view = memoryview(data)
    written = 0
    while written < len(view):
        try:
            written += os.write(fd, view[written:])
        except Exception as error:
            return written, error
    return written, None


class CommandOutput:
    """One command's output: its log file, transcript and newest lines.

    Used from the Event Loop. ``feed`` and ``end`` apply in the order they are
    called. Once cleaning fails, the transcript goes on with the output
    decoded but not cleaned.
    """

    def __init__(
        self, cleaner: HostedObject, log: CommandLog | None, resources: contextlib.ExitStack
    ) -> None:
        self._cleaner = cleaner
        self._log = log
        self._lines = OutputLines(head_chars=COMMAND_HEAD_CHARS, tail_chars=COMMAND_TAIL_CHARS)
        self._uncleaned: _Uncleaned | None = None
        # The interpretation and pending bytes after the last acknowledged update.
        self._decoder_state: DecoderState | None = None
        self._raw_bytes = 0
        # A digest computed from the log itself during restart recovery
        # cannot establish what a previous server received from the pipe.
        self._raw_hash = hashlib.sha256() if log is not None else None
        self._eof = False
        self._ended = False
        self._resources: contextlib.ExitStack | None = resources

    @classmethod
    async def open(
        cls,
        host: InterpreterHost,
        log: CommandLog | None,
        run_blocking: Callable[..., Awaitable[Any]],
    ) -> CommandOutput:
        """Clean on *host* and take ownership of *log* if opening succeeds."""
        with contextlib.ExitStack() as resources:
            resources.enter_context(host.reserve())
            await run_blocking(host.prepare)
            cleaner = host.open(
                OutputCleaner, head_chars=COMMAND_HEAD_CHARS, tail_chars=COMMAND_TAIL_CHARS
            )
            resources.callback(cleaner.close)
            return cls(cleaner, log, resources.pop_all())

    # Feeding

    async def feed(self, data: bytes) -> None:
        """Append output bytes to the log file, then clean them into the transcript.

        Raises when cleaning fails; these bytes and all later ones enter the
        transcript uncleaned.
        """
        if not data or self._ended:
            return
        if self._log is not None:
            await self._log.write(data)
        if self._uncleaned is not None:
            self._uncleaned.feed(data)
            return
        try:
            update = await self._cleaner.call("feed", data)
        except Exception:
            self._close_cleaner()
            self._uncleaned = _Uncleaned(self._lines, self._decoder_state)
            self._uncleaned.feed(data)
            raise
        self._lines.apply(update)
        self._decoder_state = update.decoder_state
        # A write can run ahead of the transcript. Commit its prefix only when
        # the matching clean lines are visible in the same report.
        self._raw_bytes += len(data)
        if self._raw_hash is not None:
            self._raw_hash.update(data)

    async def end(self) -> None:
        """The output ended: complete the line still being written.

        Raises when cleaning fails; the line is completed as it was.
        """
        if self._ended:
            return
        self._ended = True
        if self._uncleaned is None:
            try:
                update = await self._cleaner.call("end")
            except Exception:
                self._uncleaned = _Uncleaned(self._lines, self._decoder_state)
                self._uncleaned.end()
                raise
            finally:
                # Child processes can outlive the output pipe.
                self._close_cleaner()
            self._lines.apply(update)
            self._decoder_state = update.decoder_state
            self._eof = True
            return
        self._uncleaned.end()

    @property
    def log_loss(self) -> LogLoss | None:
        """What the log file misses once writing it failed; None while it holds
        every byte, and without one."""
        return None if self._log is None else self._log.loss

    # Reading

    def transcript(self) -> CommandTranscript:
        """The first and the last lines; the line still being written is the last."""
        head, head_cut, tail, tail_cut, total = self._lines.snapshot()
        decoding = (
            self._uncleaned.decoder_state() if self._uncleaned is not None else self._decoder_state
        )
        return CommandTranscript(
            head=head,
            tail=tail,
            total_lines=total,
            head_cut=head_cut,
            tail_cut=tail_cut,
            inferred_encoding=None if decoding is None else decoding.inferred_encoding,
            raw_bytes=self._raw_bytes,
            raw_sha256=(
                self._raw_hash.hexdigest()
                if self._raw_hash is not None and self._uncleaned is None
                else None
            ),
            eof=self._eof,
        )

    def latest(self, lines: int) -> str:
        """The newest *lines* lines (at most ``COMMAND_RECENT_LINES``) as text."""
        return self._lines.latest(min(lines, COMMAND_RECENT_LINES))

    # Closing

    async def aclose(self) -> None:
        """Release the cleaner and drain the log before giving up its lease."""
        self._close_cleaner()
        if (log := self._log) is not None:
            await log.aclose()
            # A retained transcript needs only the log's loss information.
            # A successful log would keep its completed write and close Tasks.
            if log.loss is None:
                self._log = None

    def close(self) -> None:
        """Blocking fallback without an Event Loop."""
        self._close_cleaner()
        if self._log is not None:
            self._log.close()

    def _close_cleaner(self) -> None:
        resources, self._resources = self._resources, None
        if resources is not None:
            resources.close()


@dataclass(frozen=True, slots=True)
class LogSnapshot:
    """A command's log file as restart recovery reads it."""

    transcript: CommandTranscript
    # When the file was last written, in seconds since the epoch.
    modified_at: float


async def read_log(
    host: InterpreterHost, path: Path, *, run_blocking: Callable[..., Awaitable[Any]]
) -> LogSnapshot | None:
    """The transcript of the log file *path*, cleaned on *host* as the output was.

    The file holds every byte the command wrote while the server that ran it
    lived. None when the file cannot be read or *host* is closed.
    """
    try:
        status = await run_blocking(os.stat, path)
        size = status.st_size
        if size > _RECOVERY_HEAD_BYTES + _RECOVERY_TAIL_BYTES:
            lines = await run_blocking(_plain_line_count, path)
        else:
            lines = None
        if lines is not None:
            head = await _clean_range(host, path, 0, _RECOVERY_HEAD_BYTES, run_blocking)
            tail = await _clean_range(
                host, path, size - _RECOVERY_TAIL_BYTES, _RECOVERY_TAIL_BYTES, run_blocking
            )
            # Never publish a boundary fragment. Redraws can leave an entire
            # window in its local head, including the final status line.
            if (
                head.total_lines > len(head.head)
                and tail.tail
                and tail.total_lines > len(tail.tail)
                and lines > len(head.head) + len(tail.tail)
            ):
                transcript = CommandTranscript(
                    head=head.head,
                    tail=tail.tail,
                    total_lines=lines,
                    head_cut=head.head_cut,
                    tail_cut=tail.tail_cut,
                    inferred_encoding=head.inferred_encoding or tail.inferred_encoding,
                )
                return LogSnapshot(transcript, status.st_mtime)
        transcript = await _clean_range(host, path, 0, size, run_blocking)
    except OSError, RuntimeError:
        return None
    return LogSnapshot(transcript, status.st_mtime)


async def _clean_range(
    host: InterpreterHost,
    path: Path,
    start: int,
    length: int,
    run_blocking: Callable[..., Awaitable[Any]],
) -> CommandTranscript:
    """The transcript of *length* bytes of *path* from *start* on."""
    output = await CommandOutput.open(host, None, run_blocking)
    async with contextlib.AsyncExitStack() as resources:
        resources.callback(output.close)

        async def close_log_reader(fd: int) -> None:
            await settle_before_cancelling(run_blocking(os.close, fd))

        def open_log_reader() -> int:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            # Register ownership before the worker's result crosses the await.
            resources.push_async_callback(close_log_reader, fd)
            return fd

        fd = await settle_before_cancelling(run_blocking(open_log_reader))
        offset, end = start, start + length
        while offset < end:
            data = await settle_before_cancelling(
                run_blocking(_read_at, fd, offset, min(_RECOVERY_CHUNK_BYTES, end - offset))
            )
            if not data:
                raise OSError("Command log ended before its recorded size")
            offset += len(data)
            # When cleaning fails, these bytes and the rest enter uncleaned.
            with contextlib.suppress(Exception):
                await output.feed(data)
        with contextlib.suppress(Exception):
            await output.end()
        return output.transcript()


def _read_at(fd: int, offset: int, size: int) -> bytes:
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, size)


def _plain_line_count(path: Path) -> int | None:
    """Count LF only when the byte stream establishes complete decoded lines."""
    lines = 0
    last = b""
    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            # UTF-16 (even mid-stream) can carry 0x0a inside a non-LF
            # character. Check both BOM bytes separately across chunk edges.
            if b"\x00" in chunk or b"\xff" in chunk or b"\xfe" in chunk:
                return None
            lines += chunk.count(b"\n")
            last = chunk[-1:]
    # A trailing fragment can vanish after control/escape processing.
    return lines if last == b"\n" else None


class _Uncleaned:
    """Output after cleaning failed: decoded and split into lines, not cleaned.

    Decoding goes on from the cleaner's last acknowledged state, including its
    encoding and undecided bytes, so a character split across the failure stays whole.
    """

    def __init__(self, lines: OutputLines, decoder_state: DecoderState | None) -> None:
        self._decoder = CommandOutputDecoder(track_lines=False, ansi_fallback=True)
        if decoder_state is not None:
            self._decoder.setstate(decoder_state)
        self._lines = lines

    def decoder_state(self) -> DecoderState:
        return self._decoder.getstate()

    def feed(self, data: bytes) -> None:
        self._add(self._decoder.decode(data).decode("utf-8"))

    def end(self) -> None:
        self._add(self._decoder.decode(b"", final=True).decode("utf-8"))
        self._lines.end()

    def _add(self, text: str) -> None:
        if text:
            self._lines.add_text(text.replace("\r\n", "\n"))


def complete_output(path: Path, transcript: CommandTranscript, limit: int) -> str:
    """Rebuild the clean text of one immutable report from its log prefix (blocking)."""
    expected = path.lstat()
    if is_link_status(expected) or not stat.S_ISREG(expected.st_mode) or expected.st_nlink != 1:
        raise OSError("Expected a regular command log with no links")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    if sys.platform != "win32":
        flags |= os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags)
    try:
        if not os.path.samestat(expected, os.fstat(fd)):
            raise OSError("Command log changed while opening")

        def prefix() -> Iterator[bytes]:
            digest = hashlib.sha256()
            remaining = transcript.raw_bytes
            while remaining:
                data = os.read(fd, min(remaining, _RECOVERY_CHUNK_BYTES))
                if not data:
                    raise OSError("Command log ended early")
                remaining -= len(data)
                digest.update(data)
                yield data
            if digest.hexdigest() != transcript.raw_sha256:
                raise OSError("Command log no longer matches the captured output")

        return OutputCleaner.complete_text(prefix(), final=transcript.eof, limit=limit)
    finally:
        os.close(fd)


__all__ = [
    "CommandLog",
    "CommandOutput",
    "LogSnapshot",
    "command_output_host",
    "complete_output",
    "read_log",
]


def open_log(
    temporary_files: TemporaryFileManager, owner: SessionAddress
) -> tuple[TemporaryFileLease, int]:
    """Create the command's private log file in its Session's folder and open it (blocking)."""
    lease = temporary_files.create(
        COMMAND_TEMPORARY_CATEGORY,
        ".log",
        owner=artifact_owner(owner.project_id, owner.agent_id, owner.session_id),
    )
    try:
        if os.name != "nt":
            lease.path.chmod(0o600)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
        return lease, os.open(lease.path, flags, 0o600)
    except BaseException:
        lease.finish()
        raise
