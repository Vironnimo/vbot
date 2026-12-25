"""Directory inventories for one prompt render and versioned reads of prompt files."""

from __future__ import annotations

import os
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Lock

from core.utils.file_status import exists_strict

# Each synchronous assembly observes membership afresh. Combined with content
# checks this also catches a new override, a rename, or deletion between builds.
_directories: ContextVar[dict[Path, frozenset[str] | None] | None] = ContextVar(
    "prompt_directories", default=None
)


@contextmanager
def prompt_file_reads() -> Iterator[None]:
    with _directories.set({}):
        yield


def missing_prompt_file(path: Path) -> bool:
    """Skip absent files within a render. Keep the normal read path on inspection errors."""
    directories = _directories.get()
    if directories is None:
        return False
    parent = path.parent
    if parent not in directories:
        try:
            with os.scandir(parent) as entries:
                directories[parent] = frozenset(os.path.normcase(entry.name) for entry in entries)
        except FileNotFoundError, NotADirectoryError:
            directories[parent] = frozenset()
        except OSError:
            # A caller may read a known filename without directory-listing permission.
            directories[parent] = None
    names = directories[parent]
    return names is not None and os.path.normcase(path.name) not in names


_text_versions: OrderedDict[tuple[str, int, int, int, int, int], str] = OrderedDict()
_text_lock = Lock()


def read_prompt_text(path: Path) -> str | None:
    """Read a user copy, returning None only when its directory entry is absent."""
    # The open handle enforces current read access and identifies the actual
    # file even if an editor replaces its path concurrently.
    try:
        handle = path.open("r", encoding="utf-8")
    except FileNotFoundError, NotADirectoryError:
        if exists_strict(path, follow_symlinks=False):
            # A dangling link still owns this name. Do not switch to defaults.
            raise
        return None
    with handle:
        status = os.fstat(handle.fileno())
        if time.time_ns() - status.st_mtime_ns < 2_000_000_000:
            # A coarse timestamp can cover several recent same-size writes.
            return handle.read()
        version = (
            str(path),
            status.st_dev,
            status.st_ino,
            status.st_mtime_ns,
            status.st_ctime_ns,
            status.st_size,
        )
        with _text_lock:
            cached = _text_versions.get(version)
            if cached is not None:
                _text_versions.move_to_end(version)
                return cached
        text = handle.read()
        with _text_lock:
            _text_versions[version] = text
            if len(_text_versions) > 256:
                _text_versions.popitem(last=False)
        return text
