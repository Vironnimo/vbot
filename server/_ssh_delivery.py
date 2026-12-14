"""Adapt one authorized SFTP handle to the ordinary signed-file response."""

from __future__ import annotations

import asyncio
import os
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from threading import Lock
from typing import BinaryIO, cast, override
from weakref import WeakValueDictionary

from core.chat._ssh_output import open_ssh_original
from core.computers.ssh import SshDirectory
from core.utils.canonical_file import VerifiedFile
from core.utils.workers import BoundedWorkerPool
from server.file_delivery import FileDelivery, OpenedFile, _original_presentation

_SLOTS: WeakValueDictionary[
    tuple[asyncio.AbstractEventLoop, BoundedWorkerPool], asyncio.Semaphore
] = WeakValueDictionary()
_SLOTS_LOCK = Lock()


def ssh_capacity(workers: BoundedWorkerPool) -> asyncio.Semaphore:
    # A slow browser holds the SSH process even between worker calls. Keep the
    # number of open transports bounded for the duration of the entire response.
    key = asyncio.get_running_loop(), workers
    with _SLOTS_LOCK:
        return _SLOTS.setdefault(key, asyncio.Semaphore(workers.max_workers))


@dataclass(frozen=True, kw_only=True)
class _SshOpenedFile(OpenedFile):
    resources: ExitStack

    @override
    def close(self) -> None:
        self.resources.close()


def open_ssh_file(delivery: FileDelivery, token: str) -> OpenedFile | None:
    # A bound capability may have expired while waiting for host capacity.
    claims = delivery.ssh_claims(token)
    if claims is None:
        return None
    target, path = claims
    try:
        directory = SshDirectory.from_dict(target)
        with ExitStack() as stack:
            stream, info = stack.enter_context(open_ssh_original(directory, path))
            # Use only the basename for MIME detection and Content-Disposition.
            # No local filesystem operation may consume the remote path.
            name = PurePosixPath(path).name.replace("\\", "_").replace(":", "_")
            status = os.stat_result(
                (info.mode, 0, 0, 1, 0, 0, info.size, info.mtime, info.mtime, info.mtime)
            )
            handle = VerifiedFile(Path(name), cast(BinaryIO, stream), status)
            return _SshOpenedFile(_original_presentation(handle), handle, resources=stack.pop_all())
    except OSError, ValueError:
        return None
