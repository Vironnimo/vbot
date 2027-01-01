"""Command output cleaning, live output, transcript and raw log files."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import re
import threading
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from core.storage.temp_files import TemporaryFileManager, artifact_owner
from core.tools import _command_decoding as command_decoding_module
from core.tools import _command_output as command_output_module
from core.tools._command_cleaning import OutputCleaner, OutputUpdate
from core.tools._interpreter_host import InterpreterHost
from core.tools.command_manager import (
    COMMAND_HEAD_CHARS,
    COMMAND_TAIL_CHARS,
    COMMAND_TEMPORARY_CATEGORY,
    CommandReport,
)
from tests.core.tools.command_manager_helpers import (
    OWNER,
    Harness,
    command_harness,
    run_inline,
    turns,
)
from tests.core.tools.command_manager_helpers import (
    command_manager_fixture as command_manager_fixture,
)


@pytest.mark.asyncio
async def test_only_overlapping_cleaners_start_more_output_workers() -> None:
    host = command_output_module.command_output_host(workers=2)

    def wait_for_starts() -> bool:
        # close() joins ready workers only. Let it reclaim every interpreter.
        with host._changed:
            return host._changed.wait_for(lambda: not host._starting, timeout=5)

    try:
        first = await command_output_module.CommandOutput.open(host, None, asyncio.to_thread)
        await first.end()
        second = await command_output_module.CommandOutput.open(host, None, asyncio.to_thread)
        await first.aclose()
        # Count starts, including any still running in the background.
        assert host._started == 1
        third = await command_output_module.CommandOutput.open(host, None, asyncio.to_thread)
        assert host._started == 2
        second.close()
        third.close()
    finally:
        ready = await asyncio.to_thread(wait_for_starts)
        await asyncio.to_thread(host.close)
        assert ready


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chunks", "lines"),
    [
        (
            [b"\x1b[31mred\x1b[0m plain\n", b"\x1b]0;title\x07after title\n"],
            ["red plain", "after title"],
        ),
        (
            [b"progress 10%\rprogress 50%\r", b"progress 100%\nabcdef\r", b"XY\rZ\n"],
            ["progress 100%", "ZYcdef"],
        ),
        (
            [b"first\r\x1b[", b"Kok\nsecond\rOK\x1b[0", b"K\nthird\x1b[2K\rOK\n"],
            ["ok", "OK", "OK"],
        ),
        # A CRLF split between reads ends the line like one.
        ([b"kept\r", b"\nnext\r\n"], ["kept", "next"]),
        ([b"abd\x08c\n"], ["abc"]),
        (["ä".encode()[:1], "ä".encode()[1:] + b" \xff ok\n"], ["ä � ok"]),
        # PowerShell writes a bare ESC for `e in a double-quoted string.
        ([b"literal \x1bexpected\nend", b"\x1b"], ["literal \\x1bexpected", "end\\x1b"]),
        ([b"end", b"\x1b["], ["end"]),
        # C1 code points are text to a UTF-8 terminal: each is dropped, none
        # starts a sequence that hides the rest of the line.
        (
            ["Grüße und mehr\n".encode().decode("latin-1").encode(), "a\x85b\x9bc\x90d\n".encode()],
            ["GrÃ¼Ãe und mehr", "abcd"],
        ),
        ([b"no line break"], ["no line break"]),
        (["Grüße\n".encode("utf-16-le")], ["Grüße"]),
        (
            [bytes((byte,)) for byte in b"\xff\xfe" + "Grüße 東京 😀\n".encode("utf-16-le")],
            ["Grüße 東京 😀"],
        ),
        (
            [bytes((byte,)) for byte in b"\xfe\xff" + "東京 😀\n".encode("utf-16-be")],
            ["東京 😀"],
        ),
        (
            [b"before\n", b"\xff\xfe" + "Grüße 東京 😀\n".encode("utf-16-le"), b"after\n"],
            ["before", "Grüße 東京 😀", "after"],
        ),
    ],
    ids=[
        "escapes",
        "redrawn-line",
        "explicitly-cleared-redraw",
        "split-line-break",
        "backspace",
        "utf-8",
        "data-escape",
        "unfinished-control",
        "c1-code-points",
        "last-line",
        "utf-16-le-unmarked",
        "utf-16-le-split",
        "utf-16-be-split",
        "mixed-encodings",
    ],
)
async def test_output_is_clean_text(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, chunks: list[bytes], lines: list[str]
) -> None:
    monkeypatch.setattr(command_decoding_module, "windows_ansi_encoding", lambda: None)
    command_id, process = await harness.launch()
    assert re.fullmatch(r"cmd_[0-9a-hjkmnp-tv-z]{12}", command_id)
    for chunk in chunks:
        process.write(chunk)
    process.exit(0)

    assert await harness.manager.wait(command_id, seconds=None) == "ended"
    report = await harness.finish(command_id)

    assert report.transcript.head == tuple(lines)
    assert (report.status, report.exit_code, report.stop_reason) == ("completed", 0, None)
    assert report.pid == process.pid and report.owner == OWNER
    assert process.released and process.tree.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("ansi", [None, "cp1252"])
@pytest.mark.parametrize("chunk_size", [1, 4096], ids=["bytewise", "whole"])
@pytest.mark.parametrize(
    "ansi_output", [b"pg_ctl: kein Server l\xe4uft\n", b"l\xe4"], ids=["line", "eof"]
)
async def test_invalid_utf8_can_use_windows_ansi_without_changing_utf_or_raw_logs(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
    ansi: str | None,
    chunk_size: int,
    ansi_output: bytes,
) -> None:
    monkeypatch.setattr(command_decoding_module, "windows_ansi_encoding", lambda: ansi)
    raw = (
        "utf8 ä € 😀\n".encode()
        + b"\xff\xfe"
        + "utf16 東京 😀\n".encode("utf-16-le")
        + "utf8 ä € 😀\n".encode()
        + ansi_output
    )
    command_id, process = await harness.launch()
    for offset in range(0, len(raw), chunk_size):
        process.write(raw[offset : offset + chunk_size])
    process.exit(0)
    report = await harness.finish(command_id)
    assert report.transcript.head == (
        "utf8 ä € 😀",
        "utf16 東京 😀",
        "utf8 ä € 😀",
        ansi_output.decode(ansi or "utf-8", errors="replace").rstrip("\n"),
    )
    assert report.transcript.inferred_encoding == ansi
    assert report.log_path is not None and report.log_path.read_bytes() == raw
    host = InterpreterHost.in_process()
    try:
        recovered = await command_output_module.read_log(
            host, report.log_path, run_blocking=run_inline
        )
        assert recovered is not None and recovered.transcript == report.transcript
    finally:
        host.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        b"\xff\xfe" + ("Status 上\n" * 5000).encode("utf-16-le"),
        b"\xfe\xff" + ("Status 上\n" * 5000).rstrip().encode("utf-16-be"),
        b"header\n" * 5000 + (b"x" * 1024 + b"\r\x1b[K") * 70 + b"finished\n",
    ],
    ids=["utf16-le", "utf16-be-no-lf", "redrawn"],
)
async def test_large_log_recovery_matches_the_streaming_cleaner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: bytes
) -> None:
    path = tmp_path / "command.log"
    path.write_bytes(raw)
    host = InterpreterHost.in_process()
    try:
        whole = await command_output_module.read_log(host, path, run_blocking=run_inline)
        monkeypatch.setattr(command_output_module, "_RECOVERY_HEAD_BYTES", 4096)
        monkeypatch.setattr(command_output_module, "_RECOVERY_TAIL_BYTES", 65_536)
        windowed = await command_output_module.read_log(host, path, run_blocking=run_inline)
        assert whole is not None and windowed == whole
        assert path.read_bytes() == raw
    finally:
        host.close()


@pytest.mark.asyncio
async def test_cancelling_log_recovery_closes_a_just_opened_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "command.log"
    path.write_bytes(b"output\n")
    descriptors: list[int] = []
    opened = asyncio.Event()
    resume = asyncio.Event()
    original_open = os.open

    def open_log(target: Path, flags: int, *args: Any, **kwargs: Any) -> int:
        descriptor = original_open(target, flags, *args, **kwargs)
        if target == path:
            descriptors.append(descriptor)
        return descriptor

    async def run_blocking[Result](function: Callable[..., Result], *args: Any) -> Result:
        result = function(*args)
        if descriptors and not opened.is_set():
            opened.set()
            await resume.wait()
        return result

    monkeypatch.setattr(command_output_module.os, "open", open_log)
    host = InterpreterHost.in_process()
    reading = asyncio.create_task(
        command_output_module.read_log(host, path, run_blocking=run_blocking)
    )
    try:
        async with asyncio.timeout(2):
            await opened.wait()
        reading.cancel()
        await asyncio.sleep(0)
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await reading
        [descriptor] = descriptors
        with pytest.raises(OSError) as closed:
            os.fstat(descriptor)
        assert closed.value.errno == errno.EBADF
    finally:
        resume.set()
        await asyncio.gather(reading, return_exceptions=True)
        for descriptor in descriptors:
            with contextlib.suppress(OSError):
                os.close(descriptor)
        host.close()


def test_sync_close_reclaims_log_when_loop_stops_before_release(tmp_path: Path) -> None:
    files = TemporaryFileManager(tmp_path)
    lease, fd = command_output_module.open_log(files, OWNER)
    log = command_output_module.CommandLog(lease, fd, run_inline)

    async def stop() -> None:
        # Schedule close on the final loop turn, leaving its task unstarted.
        asyncio.get_running_loop().call_soon(log.close)

    asyncio.run(stop())
    log.close()
    with pytest.raises(OSError):
        os.fstat(fd)
    os.utime(lease.path, (0, 0))
    files.sweep()
    assert not lease.path.exists()


@pytest.mark.asyncio
async def test_a_slow_log_close_does_not_hold_up_other_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    closing = asyncio.Event()
    release = threading.Event()
    closed_by: list[int] = []
    close = os.close

    async with command_harness(tmp_path, run_blocking=None) as commands:
        slow, process = await commands.launch()
        path = commands.manager.report(slow).log_path
        assert path is not None
        log = path.stat()

        def hold_close(fd: int) -> None:
            if os.path.samestat(os.fstat(fd), log):
                closed_by.append(threading.get_ident())
                loop.call_soon_threadsafe(closing.set)
                if closed_by[-1] != loop_thread:
                    release.wait(5)
            close(fd)

        monkeypatch.setattr(command_output_module.os, "close", hold_close)
        process.exit(0)
        try:
            async with asyncio.timeout(3):
                await closing.wait()
                other, quick = await commands.launch()
                quick.exit(0)
                await commands.manager.wait_finished(other)
                report = commands.manager.report(slow)
                assert report.ended and not report.finished
        finally:
            release.set()
        await commands.manager.wait_finished(slow)
        assert len(closed_by) == 1 and loop_thread not in closed_by


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be"])
async def test_log_file_has_every_byte_the_command_wrote_as_it_arrives(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, encoding: str
) -> None:
    monkeypatch.setattr(command_decoding_module, "windows_ansi_encoding", lambda: None)
    command_id, process = await harness.launch()
    log_path = harness.manager.report(command_id).log_path
    # The log lies in its Session's own folder, which only that Session may read.
    assert log_path is not None and log_path.parent.parent.name == COMMAND_TEMPORARY_CATEGORY
    assert log_path.parent.name == artifact_owner(
        OWNER.project_id, OWNER.agent_id, OWNER.session_id
    )
    mark = {"utf-8": b"", "utf-16-le": b"\xff\xfe", "utf-16-be": b"\xfe\xff"}[encoding]
    chunks = [
        mark + "PARTIAL-".encode(encoding),
        "\r\x1b[31mred\x1b[0m\r\n".encode(encoding),
        "second\n".encode(encoding),
        b"progress 10%\rprogress 100%\n",
        b"abd\x08c \xff \x80 ",
        "ä".encode()[:1],
        "ä".encode()[1:] + b" partial",
    ]

    process.write(chunks[0])
    await turns()
    # Written as it arrives, before the command ends.
    assert log_path.read_bytes() == chunks[0]
    assert harness.manager.report(command_id).transcript.head == ("PARTIAL-",)
    for chunk in chunks[1:3]:
        process.write(chunk)
    await turns()
    # A short second UTF-16 line is visible immediately too, not held back
    # until the command ends while looking for a possible encoding change.
    assert harness.manager.report(command_id).transcript.head == ("redTIAL-", "second")
    assert log_path.read_bytes() == b"".join(chunks[:3])
    for chunk in chunks[3:]:
        process.write(chunk)
    process.exit(0)
    report = await harness.finish(command_id)

    assert log_path.read_bytes() == b"".join(chunks)
    assert report.log_path == log_path
    assert report.transcript.head == ("redTIAL-", "second", "progress 100%", "abc � � ä partial")


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be", "cp1252"])
@pytest.mark.parametrize("advanced", [False, True], ids=["before-update", "after-update"])
async def test_output_that_cannot_be_cleaned_is_kept_uncleaned_and_logged_whole(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    encoding: str,
    advanced: bool,
) -> None:
    monkeypatch.setattr(command_decoding_module, "windows_ansi_encoding", lambda: "cp1252")
    command_id, process = await harness.launch()
    log_path = harness.manager.report(command_id).log_path
    # The first chunk ends inside a character in the current encoding. Both
    # the encoding choice and its unfinished character must survive failure.
    mark = {"utf-16-le": b"\xff\xfe", "utf-16-be": b"\xfe\xff"}.get(encoding, b"")
    first = mark + "\x1b[1mcollected\x1b[0m 3 items\nGr".encode(encoding) + "ü".encode(encoding)[:1]
    process.write(first)
    await turns()
    feed = OutputCleaner.feed

    def broken(cleaner: OutputCleaner, data: bytes) -> OutputUpdate:
        if advanced:
            # A worker can fail after applying the chunk but before its
            # update arrived; only the last acknowledged state counts.
            feed(cleaner, data)
        raise ValueError("cleaner bug")

    monkeypatch.setattr(OutputCleaner, "feed", broken)
    later = [
        "ü".encode(encoding)[1:] + "n\n".encode(encoding),
        b"\x1b[32mpassed\x1b[0m 1\r\n",
        b"passed 2\n",
        b"passed 3",
    ]
    for chunk in later:
        process.write(chunk)
    await turns()

    # The pipe is still read: the command never waits on a full one.
    assert process.unread == 0
    process.exit(1)
    report = await harness.finish(command_id)
    assert (report.status, report.exit_code) == ("failed", 1)
    # The later output is decoded but not cleaned, from where the cleaner's
    # decoding stopped; nothing of it is lost.
    assert report.transcript.head == (
        "collected 3 items",
        "Grün",
        "\x1b[32mpassed\x1b[0m 1",
        "passed 2",
        "passed 3",
    )
    assert log_path is not None and report.log_path == log_path
    assert log_path.read_bytes() == first + b"".join(later)
    assert report.transcript.inferred_encoding == ("cp1252" if encoding == "cp1252" else None)
    errors = [record for record in caplog.records if record.levelname == "ERROR"]
    assert len(errors) == 1


@pytest.mark.parametrize(
    "kept", [b"first\nsecond\nth", b"fir", b""], ids=["later-part", "first-part", "nothing"]
)
@pytest.mark.parametrize("unexpected", [False, True], ids=["os-error", "unexpected-error"])
@pytest.mark.asyncio
async def test_a_log_file_that_cannot_be_written_reports_what_it_kept_and_why(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    kept: bytes,
    unexpected: bool,
) -> None:
    command_id, process = await harness.launch()
    log_path = harness.manager.report(command_id).log_path
    failure = (
        RuntimeError("Unexpected write failure")
        if unexpected
        else OSError(errno.ENOSPC, "No space left on device")
    )
    room = [len(kept)]
    write = os.write

    def failing_write(fd: int, data: bytes | memoryview) -> int:
        # The real write loop must retain each partial write when its next
        # attempt fails, even if the failure is not an operating-system error.
        if not room[0]:
            raise failure
        count = write(fd, data[: room[0]])
        room[0] -= count
        return count

    monkeypatch.setattr(command_output_module.os, "write", failing_write)
    for chunk in ("first\n", "second\nthird\n", "fourth\n"):
        process.write(chunk)
        await turns()
    process.exit(0)
    report = await harness.finish(command_id)

    # The file keeps what was written before the failure; the report says how
    # much and why, and names no file that holds nothing. The transcript goes on.
    assert report.log_loss is not None and report.log_loss.error is failure
    assert (report.log_loss.kept_bytes, report.log_loss.kept_lines) == (
        len(kept),
        kept.count(b"\n"),
    )
    assert report.log_path == (log_path if kept else None)
    assert log_path is not None and log_path.read_bytes() == kept
    assert report.transcript.head == ("first", "second", "third", "fourth")
    warnings = [record for record in caplog.records if record.levelname == "WARNING"]
    assert len(warnings) == 1 and "log file" in warnings[0].getMessage()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "output", ["lines", "one-line", "erased-redraw", "erased-long-line", "erased-line-end"]
)
async def test_transcript_keeps_the_first_and_the_last_characters_of_any_output(
    harness: Harness, output: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    command_id, process = await harness.launch()
    if output == "lines":
        lines = [f"line {number:05d}" for number in range(10_000)]
        text = "".join(f"{line}\n" for line in lines)
    else:
        lines = ["".join(chr(ord("a") + number % 26) for number in range(200_000))]
        text = lines[0]
    chunks = [text[start : start + 16_384] for start in range(0, len(text), 16_384)]
    if output == "one-line":
        # Redraw across the gap between the retained start and end, up to the
        # middle of the retained end. Its untouched suffix must stay visible.
        replacement = "x" * (len(text) - COMMAND_TAIL_CHARS // 2)
        chunks.extend(["\r", replacement[:16_384], replacement[16_384:]])
        lines = [replacement + text[len(replacement) :]]
    elif output == "erased-redraw":
        # An erase after the cursor cuts the old suffix, even when the redraw
        # stopped in the omitted middle of a very long line.
        replacement = "xy" * COMMAND_TAIL_CHARS
        chunks.extend(["\r", replacement, "\x1b[K"])
        lines = [replacement]
    elif output == "erased-long-line":
        # A backspace right after the line in progress was shortened to its end
        # leaves that end shorter than the tail's limit; the lines after it, also
        # those that arrive later, still replace it.
        line = text[:80_000]
        lines = [line[:-1], "", "after 1", "after 2"]
        chunks = [line[:40_000], line[40_000:] + "\x08\n\n", "after 1\nafter 2\n"]
    elif output == "erased-line-end":
        # Backspaces that erase more than the kept end of a long line leave a
        # line as long as a whole line can be: all of it is kept.
        line = text[:70_000]
        lines = [line[:29_000]]
        chunks = [line[:40_000], line[40_000:], "\x08" * 41_000]
    for chunk in chunks:
        process.write(chunk)
        await turns()
    process.exit(0)

    report = await harness.finish(command_id)
    transcript = report.transcript

    assert transcript.total_lines == len(lines)
    if output == "lines":
        # Whole lines: the first within the head's characters, the last within the tail's.
        head = (COMMAND_HEAD_CHARS + 1) // 11
        tail = (COMMAND_TAIL_CHARS + 1) // 11
        assert transcript.head == tuple(lines[:head])
        assert transcript.tail == tuple(lines[-tail:])
        assert (transcript.head_cut, transcript.tail_cut) == (0, 0)
        assert transcript.omitted_lines == len(lines) - head - tail
        # Restart recovery reads the same transcript back from the log file,
        # also one larger than the windows it reads.
        monkeypatch.setattr(command_output_module, "_RECOVERY_HEAD_BYTES", 4096)
        monkeypatch.setattr(command_output_module, "_RECOVERY_TAIL_BYTES", 65_536)
        assert report.log_path is not None
        snapshot = await command_output_module.read_log(
            InterpreterHost.in_process(), report.log_path, run_blocking=run_inline
        )
        assert snapshot is not None and snapshot.transcript == transcript
    elif output in ("one-line", "erased-redraw"):
        # A line too long for both: its start and its end.
        (line,) = lines
        assert transcript.head == (line[:COMMAND_HEAD_CHARS],)
        assert transcript.tail == (line[-COMMAND_TAIL_CHARS:],)
        assert transcript.head_cut == len(line) - COMMAND_HEAD_CHARS
        assert transcript.tail_cut == len(line) - COMMAND_TAIL_CHARS
        assert transcript.omitted_lines == 0
    else:
        # A long line erased again keeps its start, and the lines after it.
        assert transcript.head == (lines[0][:COMMAND_HEAD_CHARS],)
        assert transcript.head_cut == len(lines[0]) - COMMAND_HEAD_CHARS
        kept = lines if output == "erased-line-end" else lines[1:]
        assert (transcript.tail, transcript.tail_cut) == (tuple(kept), 0)
        assert transcript.omitted_lines == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [False, True])
async def test_progress_and_delivery_release_their_callbacks_when_done(
    harness: Harness,
    background: bool,
) -> None:
    published: list[str] = []

    async def on_output(text: str) -> None:
        published.append(text)

    def formatter(report: CommandReport) -> str:
        return report.command_id

    callback = weakref.ref(on_output)
    delivery = weakref.ref(formatter)
    command_id, process = await harness.launch(on_output=on_output, formatter=formatter)
    del on_output, formatter
    process.write("a\n")
    await turns()
    process.write("b\n")
    await turns()
    assert published == ["a"]
    await harness.advance(0.5)
    assert published == ["a", "a\nb"]

    if background:
        harness.manager.to_background(command_id, deliver=True)
        process.write("c\n")
        await harness.advance(1.0)
        assert harness.manager.latest_output(command_id, 2) == "b\nc"
    else:
        process.exit(0)
        await harness.finish(command_id)
        assert harness.manager.latest_output(command_id, 2) == "a\nb"
    assert published == ["a", "a\nb"]
    # The report remains available, but the callback can own a whole Run.
    assert callback() is None
    if background:
        process.exit(0)
        await harness.finish(command_id)
        assert harness.sink.bodies == [command_id]
    # The delivery formatter can own the Run's Permission Boundary.
    assert delivery() is None
