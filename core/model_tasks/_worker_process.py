"""JSON-line transport for local Model worker children.

Task adapters own reply semantics and scheduling; this transport owns the child,
ASCII request lines, exchange deadlines and process-tree cleanup.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Generator, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from threading import Event, Lock, Timer
from typing import Any

from core.utils.workers import OwnerWorkerPools

# Termination and executor joins must run independently of the inference
# worker they release, including when another local model is also shutting down.
MODEL_CLEANUP_WORKERS = OwnerWorkerPools[object](name="model-cleanup", max_workers=1)


class WorkerStoppedError(RuntimeError):
    """An exchange reached EOF, possibly because its owner ended the child."""

    def __init__(self, reason: str) -> None:
        super().__init__("Local Model worker exited")
        self.reason = reason


class JsonLineWorker:
    """One isolated child with blocking, caller-serialized JSON-line exchanges."""

    def __init__(
        self,
        python: Path,
        script: Path,
        arguments: Sequence[str],
        *,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        from core.utils.processes import subprocess_creation_flags

        self._ending = Lock()
        self._stop_io = Event()
        self._output = bytearray()
        self._ended = ""
        self._process = subprocess.Popen(
            [str(python), "-I", "-B", str(script), *arguments],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            creationflags=subprocess_creation_flags(),
            start_new_session=os.name != "nt",
            env={
                **os.environ,
                "PYTHONUTF8": "1",
                "TOKENIZERS_PARALLELISM": "false",
                **(environment or {}),
            },
        )
        assert self._process.stdin is not None and self._process.stdout is not None
        try:
            self._make_nonblocking()
        except BaseException:
            self.close()
            raise

    def _make_nonblocking(self) -> None:
        assert self._process.stdin is not None and self._process.stdout is not None
        os.set_blocking(self._process.stdin.fileno(), False)
        os.set_blocking(self._process.stdout.fileno(), False)

    def _await_pipe(self) -> None:
        # Descendants may inherit a pipe: waiting for EOF can outlive the
        # actual worker. Both reads and partial writes must remain interruptible.
        if self._stop_io.wait(0.01):
            raise WorkerStoppedError(self._ended)

    def _write(self, request: Mapping[str, Any]) -> None:
        stream = self._process.stdin
        assert stream is not None
        remaining = memoryview((json.dumps(request) + "\n").encode("ascii"))
        while remaining and not self._stop_io.is_set():
            written = stream.write(remaining)
            if written:
                remaining = remaining[written:]
            else:
                if self._process.poll() is not None:
                    raise WorkerStoppedError(self._ended)
                self._await_pipe()

    def _readline(self, limit: int) -> bytes:
        stream = self._process.stdout
        assert stream is not None
        searched = 0
        while not self._stop_io.is_set():
            end = self._output.find(b"\n", searched)
            if limit > 0:
                size = end if end >= 0 else len(self._output)
                # A trailing CR can be the first byte of a split CRLF delimiter.
                if self._output.endswith(b"\r", 0, size):
                    size -= 1
                if size > limit:
                    raise ValueError("Local Model worker reply exceeded its line limit")
            if end >= 0:
                line = bytes(self._output[:end])
                del self._output[: end + 1]
                return line
            searched = len(self._output)
            chunk = stream.read(64 * 1024)
            if chunk is None and self._process.poll() is not None:
                # The last frame may have arrived between the empty read and exit.
                chunk = stream.read(64 * 1024) or b""
            if chunk is None:
                self._await_pipe()
            elif not chunk:
                break
            else:
                self._output.extend(chunk)
        raise WorkerStoppedError(self._ended)

    def exchange(
        self, request: Mapping[str, Any], deadline: float, *, read_limit: int = -1
    ) -> Generator[dict[str, Any]]:
        """Yield reply frames; close the iterator once the adapter has its answer.

        ASCII JSON also works when an isolated child reads its console code page.
        Ending the child from another thread releases a blocked pipe read; the
        first ending reason survives subsequent cancellation or cleanup.
        """
        process = self._process
        assert process.stdin is not None and process.stdout is not None
        timer = Timer(deadline, self.end, ("deadline",))
        timer.daemon = True
        timer.start()
        try:
            self._write(request)
            while True:
                yield json.loads(self._readline(read_limit))
        except OSError, ValueError:
            if not self._ended:
                raise
        finally:
            timer.cancel()
        raise WorkerStoppedError(self._ended)

    def end(self, reason: str) -> None:
        """End the process tree once, retaining why the first owner ended it."""
        from core.utils.processes import kill_process_tree

        with self._ending:
            self._ended = self._ended or reason
            self._stop_io.set()
            process = self._process
            if process.poll() is None:
                try:
                    kill_process_tree(process)
                except OSError:
                    with suppress(OSError):
                        process.kill()
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=10)

    def close(self) -> None:
        self.end("closed")
        for stream in (self._process.stdin, self._process.stdout):
            if stream is not None:
                with suppress(OSError):
                    stream.close()
