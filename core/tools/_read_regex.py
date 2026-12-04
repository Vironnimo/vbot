"""An owned CPython matcher for read. The child branch uses only the stdlib."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from asyncio.subprocess import PIPE, Process
from contextlib import suppress
from pathlib import Path


class RegexWorker:
    """One isolated interpreter for a bounded search; file access stays with read."""

    def __init__(self, pattern: re.Pattern[str], *, deadline: float, match_seconds: float) -> None:
        self._pattern = pattern
        self._deadline = deadline
        self._match_seconds = match_seconds
        self._process: Process | None = None

    async def start(self) -> None:
        from core.utils.processes import subprocess_creation_flags
        from core.utils.python_process import python_executable

        executable = python_executable()
        if sys.platform == "win32" and sys.prefix != sys.base_prefix:
            # The venv EXE is a launcher with a separate interpreter process.
            # The isolated stdlib worker must itself be the child we can kill.
            executable = getattr(sys, "_base_executable", None) or executable
        self._process = await asyncio.create_subprocess_exec(
            executable,
            "-I",
            "-S",
            "-B",
            "-u",
            str(Path(__file__).resolve()),
            stdin=PIPE,
            stdout=PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess_creation_flags(),
        )
        process = self._process
        assert process.stdin and process.stdout
        async with asyncio.timeout(self._deadline - time.monotonic()):
            process.stdin.write(
                _packet(
                    [
                        self._pattern.pattern,
                        self._pattern.flags,
                        max(1, self._deadline - time.monotonic() + 1),
                    ]
                )
            )
            await process.stdin.drain()
            if await process.stdout.read(1) != b"R":
                raise OSError("The file search worker could not start.")

    async def search(self, lines: list[str]) -> tuple[bytes, str]:
        process = self._process
        assert process and process.stdin and process.stdout
        found = bytearray()
        reason = "the search reached its time limit"
        try:
            async with asyncio.timeout(self._deadline - time.monotonic()):
                process.stdin.write(_packet(lines))
                await process.stdin.drain()
                while len(found) < len(lines):
                    async with asyncio.timeout(self._match_seconds):
                        outcomes = await process.stdout.read(len(lines) - len(found))
                    if not outcomes:
                        return bytes(found), "the search worker stopped before finishing"
                    found.extend(outcomes)
        except TimeoutError:
            if time.monotonic() < self._deadline:
                reason = "the pattern reached its time limit"
            self._kill()
            return bytes(found), reason
        except BrokenPipeError, ConnectionResetError:
            return bytes(found), "the search worker stopped before finishing"
        return bytes(found), ""

    def _kill(self) -> None:
        if self._process is not None and self._process.returncode is None:
            with suppress(ProcessLookupError):
                self._process.kill()

    async def close(self) -> None:
        if self._process is not None:
            self._kill()
            # Drain/close both pipes and reap the actual interpreter before the
            # Tool worker releases its slot, including after cancellation.
            await self._process.communicate()


def _packet(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"


def _run() -> None:
    pattern, flags, lifetime = json.loads(sys.stdin.buffer.readline())
    if sys.platform == "linux":
        # The default disposition kills even a C-level match if the server
        # dies first. Windows server descendants inherit its kill-on-close Job.
        import signal

        signal.setitimer(signal.ITIMER_REAL, lifetime)
    compiled = re.compile(pattern, flags)
    output = sys.stdout.buffer
    output.write(b"R")
    for packet in sys.stdin.buffer:
        for line in json.loads(packet):
            output.write(b"\x01" if compiled.search(line) else b"\x00")


if __name__ == "__main__":
    _run()
