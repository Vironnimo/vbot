"""Bounded OpenSSH subprocess I/O for probes and the SFTP subsystem."""

from __future__ import annotations

import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import IO

from core.utils.processes import subprocess_creation_flags

from .ssh import SshError, ssh_client_cwd, ssh_client_env


class SshPipe:
    """Socket-like SFTP channel. The deadline also covers blocked writes on Windows."""

    def __init__(self, process: subprocess.Popen[bytes], timeout: float) -> None:
        assert (
            process.stdout is not None and process.stdin is not None and process.stderr is not None
        )
        self.process = process
        self.reader: IO[bytes] = process.stdout
        self.writer: IO[bytes] = process.stdin
        self.stderr: IO[bytes] = process.stderr
        self._diagnostic = bytearray()
        self._drain = threading.Thread(target=self._read_stderr, name="ssh-stderr", daemon=True)
        self._timer = threading.Timer(timeout, self._expire)
        self._timer.daemon = True
        self._expired = False
        self._drain.start()
        self._timer.start()

    def _read_stderr(self) -> None:
        while chunk := self.stderr.read(8192):
            # SSH errors are for classification only. Do not relay a server's
            # banner, private-key paths or arbitrary remote-controlled stderr.
            self._diagnostic += chunk[: max(0, 4096 - len(self._diagnostic))]

    def _expire(self) -> None:
        self._expired = True
        with suppress(ProcessLookupError):
            self.process.kill()

    def send(self, data: bytes) -> int:
        try:
            written = self.writer.write(data)
            self.writer.flush()
            return written
        except (BrokenPipeError, ConnectionError) as exc:
            raise self.failure() from exc

    def recv(self, size: int) -> bytes:
        data = self.reader.read(size)
        if not data:
            raise self.failure()
        return data

    def get_name(self) -> str:
        return "ssh"

    def close(self) -> None:
        # End channel input. The owner always reaps this process in finish().
        with suppress(BrokenPipeError):
            self.writer.close()

    def failure(self) -> SshError:
        if self._expired:
            return SshError("The SSH connection timed out.")
        # stdout EOF can precede both the waitable process exit and the
        # stderr-reader's final chunk. Give the local reader a bounded drain.
        self._drain.join(timeout=0.5)
        detail = bytes(self._diagnostic).lower()
        if (
            b"host key verification failed" in detail
            or b"host identification has changed" in detail
        ):
            return SshError("Verify the SSH host key in the vBot server account's known_hosts.")
        if b"permission denied" in detail:
            return SshError("The SSH host refused the vBot server account's authentication.")
        if b"subsystem request failed" in detail:
            return SshError("SSH connected, but the host refused SFTP.")
        if b"could not resolve hostname" in detail:
            return SshError("The vBot server could not resolve the SSH host.")
        if b"connection refused" in detail:
            return SshError("The SSH host refused the connection.")
        return SshError("The SSH connection ended before the operation completed.")

    def finish(self) -> None:
        self._timer.cancel()
        with suppress(ProcessLookupError):
            self.process.kill()
        self.process.wait()
        self.close()
        self.reader.close()
        self._drain.join()
        self.stderr.close()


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
    channel = SshPipe(process, timeout)
    try:
        yield channel
    finally:
        channel.finish()


def probe_command(argv: list[str], marker: bytes, *, request: bytes | None = None) -> bool:
    """Require the expected marker and exit status from a bounded, noninteractive probe."""
    with open_ssh(argv, timeout=15) as channel:
        if request is not None:
            channel.send(request)
        channel.close()
        output = channel.reader.read(4097)
        if len(output) > 4096:
            return False
        status = channel.process.wait()
        if status == 255 or channel._expired:
            raise channel.failure()
        return status == 0 and output.strip() == marker
