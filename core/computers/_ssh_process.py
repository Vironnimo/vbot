"""Bounded OpenSSH subprocess I/O for probes and the SFTP subsystem."""

from __future__ import annotations

import os
import re
import subprocess
import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from typing import IO

from core.utils.processes import subprocess_creation_flags

from .ssh import SshTransportError, ssh_client_cwd, ssh_client_env

_AUTHENTICATION_DENIED = re.compile(rb"(?m)^(?:[^\r\n]+: )?permission denied \([a-z0-9,-]*\)\.\r?$")


class SshPipe:
    """Socket-like SFTP channel. The deadline also covers blocked writes on Windows."""

    def __init__(self, process: subprocess.Popen[bytes], timeout: float) -> None:
        assert (
            process.stdout is not None and process.stdin is not None and process.stderr is not None
        )
        self.process = process
        self.reader: IO[bytes] = process.stdout
        self.writer: IO[bytes] = process.stdin
        self._diagnostic = bytearray()
        self._diagnostic_lock = threading.Lock()
        self._stop_drain = threading.Event()
        self._expired = threading.Event()
        # A local helper can inherit ssh's stderr. Its lifetime must not keep a
        # worker or the diagnostic reader waiting for EOF after ssh exits.
        os.set_blocking(process.stderr.fileno(), False)
        self._drain = threading.Thread(
            target=self._read_stderr, args=(process.stderr,), name="ssh-stderr", daemon=True
        )
        self._timer = threading.Timer(timeout, self._expire)
        self._timer.daemon = True
        self._drain.start()
        self._timer.start()

    def _read_stderr(self, stream: IO[bytes]) -> None:
        with stream:
            while not self._stop_drain.is_set():
                try:
                    chunk = os.read(stream.fileno(), 8192)
                except BlockingIOError:
                    self._stop_drain.wait(0.05)
                    continue
                except OSError:
                    return
                if not chunk:
                    return
                # Classify locally. Never relay a server's banner, key paths or stderr.
                with self._diagnostic_lock:
                    self._diagnostic += chunk[: max(0, 4096 - len(self._diagnostic))]

    def _expire(self) -> None:
        self._expired.set()
        with suppress(ProcessLookupError):
            self.process.kill()

    def send(self, data: bytes) -> int:
        try:
            written = self.writer.write(data)
            self.writer.flush()
            return written
        # The Windows CRT reports an already closed peer as OSError(EINVAL).
        except OSError as exc:
            raise self.failure() from exc

    def read(self, size: int) -> bytes:
        try:
            return self.reader.read(size)
        except OSError as exc:
            raise self.failure() from exc

    def recv(self, size: int) -> bytes:
        data = self.read(size)
        if not data:
            raise self.failure()
        return data

    def get_name(self) -> str:
        return "ssh"

    def close(self) -> None:
        # End channel input. The owner always reaps this process in finish().
        with suppress(OSError):
            self.writer.close()

    def failure(self) -> SshTransportError:
        if self._expired.is_set():
            return SshTransportError("connection", "The SSH connection timed out.")
        # stdout EOF can precede both the waitable process exit and the
        # stderr-reader's final chunk. Give the local reader a bounded drain.
        self._drain.join(timeout=0.5)
        with self._diagnostic_lock:
            detail = bytes(self._diagnostic).lower()
        if (
            b"host key verification failed" in detail
            or b"host identification has changed" in detail
        ):
            return SshTransportError(
                "host_key", "Verify the SSH host key in the vBot server account's known_hosts."
            )
        if b"subsystem request failed" in detail:
            return SshTransportError("sftp", "SSH connected, but the host refused SFTP.")
        if b"could not resolve hostname" in detail:
            return SshTransportError(
                "reachability", "The vBot server could not resolve the SSH host."
            )
        if b"connection refused" in detail:
            return SshTransportError("reachability", "The SSH host refused the connection.")
        if _AUTHENTICATION_DENIED.search(detail):
            return SshTransportError(
                "authentication",
                "The SSH host refused the vBot server account's authentication.",
            )
        message = "The SSH connection ended before the operation completed."
        if b"exec request failed" in detail or b"shell request failed" in detail:
            return SshTransportError("shell", message)
        if b"connect to host" in detail and any(
            failure in detail
            for failure in (b"timed out", b"no route to host", b"network is unreachable")
        ):
            return SshTransportError("reachability", message)
        return SshTransportError("connection", message)

    def wait_for_eof(self) -> None:
        self.close()
        if not self._expired.is_set():
            with suppress(subprocess.TimeoutExpired):
                self.process.wait(timeout=1)

    def finish(self) -> None:
        try:
            if self.process.poll() is not None:
                return
            with suppress(ProcessLookupError):
                self.process.kill()
            self.process.wait()
        finally:
            self._timer.cancel()
            self._stop_drain.set()
            self.close()
            self.reader.close()
            self._drain.join(timeout=0.5)


@contextmanager
def open_ssh(argv: list[str], *, timeout: float) -> Iterator[SshPipe]:
    process = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=ssh_client_cwd(),
        env=ssh_client_env(),
        creationflags=subprocess_creation_flags(),
    )
    with ExitStack() as startup:
        # Also reap the child and release its pipes if channel setup fails.
        startup.enter_context(process)
        startup.callback(process.kill)
        channel = SshPipe(process, timeout)
        startup.pop_all()
    try:
        yield channel
    except BaseException:
        with suppress(Exception):
            channel.finish()
        raise
    else:
        channel.finish()


def probe_output(argv: list[str], *, request: bytes | None = None) -> bytes | None:
    """Return a bounded, successful probe response, or None when the command was refused."""
    with open_ssh(argv, timeout=15) as channel:
        if request is not None:
            channel.send(request)
        channel.close()
        output = channel.read(4097)
        if len(output) > 4096:
            return None
        status = channel.process.wait()
        if status == 255 or channel._expired.is_set():
            raise channel.failure()
        return output.strip() if status == 0 else None


def probe_command(argv: list[str], marker: bytes, *, request: bytes | None = None) -> bool:
    return probe_output(argv, request=request) == marker
