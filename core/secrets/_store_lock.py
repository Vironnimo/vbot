"""Re-entrant ownership and bounded polling of the inter-process Secret Store lock."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import IO

from core.secrets._transaction import SecretStoreError
from core.utils.file_lock import acquire_file_lock, release_file_lock
from core.utils.file_status import is_dir_strict

#: The inter-process write lock beside the document.
LOCK_FILE_NAME = "secrets.lock"
_WRITE_LOCK_POLL_SECONDS = 0.05


class StoreWriteLock:
    """The caller holds the store's thread lock for the entire scope."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self._depth = 0

    def require_data_dir(self) -> None:
        # Never create the data directory here: a root without its marker would
        # be refused by the next start.
        try:
            present = is_dir_strict(self.data_dir)
        except OSError as exc:
            raise SecretStoreError(f"{self.data_dir} cannot be checked: {exc}") from exc
        if not present:
            raise SecretStoreError(f"the data directory {self.data_dir} does not exist")

    @contextmanager
    def hold(self, acquire: Callable[[Path], IO[bytes]]) -> Iterator[None]:
        if self._depth:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        self.require_data_dir()
        handle = acquire(self.data_dir / LOCK_FILE_NAME)
        self._depth = 1
        try:
            yield
        finally:
            self._depth = 0
            _release_write_lock(handle)


def lock_handle(handle: IO[bytes], timeout: float, sleep: Callable[[float], None]) -> IO[bytes]:
    deadline = time.monotonic() + timeout
    try:
        # Windows can lock bytes beyond EOF. Writing a sentinel first races
        # another writer that has already locked byte 0 of the empty file.
        while True:
            try:
                acquire_file_lock(handle.fileno())
                return handle
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise SecretStoreError(
                        "another process has been writing the Secret Store for "
                        f"{timeout:.0f} s; nothing was changed"
                    ) from exc
                sleep(_WRITE_LOCK_POLL_SECONDS)
    except BaseException:
        handle.close()
        raise


def _release_write_lock(handle: IO[bytes]) -> None:
    with suppress(OSError):
        release_file_lock(handle.fileno())
    handle.close()
