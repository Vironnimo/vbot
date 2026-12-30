"""Cache Settings snapshots and validate both passes of locked document changes."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from threading import Lock, RLock
from typing import Any, Literal, cast
from weakref import WeakValueDictionary

from core.json_documents import (
    FORMAT_VERSION_FIELD,
    JsonDocumentWriteError,
    check_json_document_writable,
    document_change,
    render_json_document,
    strip_unknown_fields,
    write_json_document,
)
from core.settings import (
    SETTINGS_FORMAT,
    SettingsValidationError,
    unusable_settings_fallback,
)
from core.settings.normalizers import stored_extension_config_keys
from core.settings.validation import decode_runtime_settings_json
from core.storage.errors import StorageError
from core.utils.atomic import AtomicWriteSyncError

# A settings file modified this recently may change again within the same
# filesystem timestamp tick, so its stat stamp cannot prove it unchanged yet.
_SETTINGS_RACY_WINDOW_NS = 3_000_000_000
_SETTINGS_LOCKS: WeakValueDictionary[str, RLock] = WeakValueDictionary()
_SETTINGS_LOCKS_GUARD = Lock()


type _Settings = dict[str, Any]
type _BeforeSettingsWrite = Callable[[_Settings, _Settings], None]
type _SettingsOperation = Literal["write", "preview"]


@dataclass(frozen=True)
class _SettingsVersion:
    encoded: str

    @cached_property
    def values(self) -> dict[str, Any]:
        """Parse once for section reads without exposing these containers."""
        return cast(dict[str, Any], json.loads(self.encoded))


class SettingsFile:
    """A private cache with a transaction lock shared by aliases of this Settings path."""

    def __init__(self, data_dir: Path, path: Path, ensure_directories: Callable[[], None]) -> None:
        self.data_dir = data_dir
        self.settings_path = path
        self.ensure_directories = ensure_directories
        self.lock = _settings_lock(path)
        # The stat stamp qualifies the last loaded version for unchanged-file reuse.
        self._cache_stamp: tuple[int, int, int] | None = None
        # Keep a private parsed view alongside the exact encoded snapshot.
        self._last_loaded: _SettingsVersion | None = None
        self.revision = 0

    def read(self, load: Callable[[], dict[str, Any] | None]) -> dict[str, Any] | _SettingsVersion:
        with self.lock:
            stamp = self._settings_stamp()
            last = self._last_loaded
            if stamp is not None and stamp == self._cache_stamp and last is not None:
                return last
            settings = load()
            if settings is None:
                if last is not None:
                    return last
                # Nothing was loaded yet, so default Permission Rules may be unknown.
                return unusable_settings_fallback(self.settings_path)
            encoded = json.dumps(settings)
            if last is None or encoded != last.encoded:
                self.revision += 1
            self._last_loaded = _SettingsVersion(encoded)
            self._cache_stamp = None
            if stamp is not None and time.time_ns() - stamp[0] >= _SETTINGS_RACY_WINDOW_NS:
                self._cache_stamp = stamp
            return settings

    def _settings_stamp(self) -> tuple[int, int, int] | None:
        try:
            stat = self.settings_path.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size, stat.st_ino)

    def load_for_update(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """Check writability before calling a mutator. Keep raw fields for patch pruning."""
        try:
            document = check_json_document_writable(self.settings_path, SETTINGS_FORMAT) or {}
        except JsonDocumentWriteError as exc:
            raise StorageError(str(exc)) from exc
        fields = cast("dict[str, Any]", strip_unknown_fields(document, SETTINGS_FORMAT.shape))
        fields.pop(FORMAT_VERSION_FIELD, None)
        return fields, document

    def change[Result](
        self,
        prepare: Callable[[_Settings, _Settings], tuple[_Settings, Result]],
        before_write: _BeforeSettingsWrite | None,
    ) -> tuple[_Settings, _Settings, Result]:
        """Check the full change before a side effect, then repeat it on the latest file."""
        while True:
            operation: _SettingsOperation = "preview" if before_write is not None else "write"
            gate = document_change(self.settings_path) if operation == "write" else nullcontext()
            with gate, self.lock:
                previous, document = self.load_for_update()
                candidate, result = prepare(previous, document)
                self.save(candidate, operation)
            if before_write is None:
                return previous, candidate, result
            # Resolving inherited access can itself need Settings and other store locks.
            before_write(previous, candidate)
            before_write = None

    def save(self, settings: Mapping[str, Any], operation: _SettingsOperation) -> None:
        """Run the same document checks for both passes. Only writes affect the cache."""
        fmt = SETTINGS_FORMAT
        # Sorting keys can change which stored Extension config wins on reload.
        if any(len(keys) > 1 for keys in stored_extension_config_keys(settings).values()):
            fmt = replace(fmt, sort_keys=False)
        if operation == "write":
            self.ensure_directories()
            self._cache_stamp = None
        try:
            committed = write_json_document(
                self.settings_path,
                settings,
                fmt,
                data_dir=self.data_dir,
                operation=operation,
            )
        except JsonDocumentWriteError as exc:
            raise StorageError(str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise StorageError(
                f"Settings contain a value that cannot be serialized: {exc}"
            ) from exc
        except AtomicWriteSyncError as exc:
            # The new entry is visible even if it is temporarily unreadable.
            # Unknown fields merged by the writer do not enter the runtime view.
            self._remember_saved_settings(
                render_json_document(settings, version=fmt.version, sort_keys=fmt.sort_keys)
            )
            raise StorageError(
                f"Settings were saved to {self.settings_path}, but vBot could not confirm "
                f"that the change will survive a system crash: {exc}"
            ) from exc
        except OSError as exc:
            raise StorageError(f"Cannot write {self.settings_path}: {exc}") from exc
        else:
            if operation == "write":
                self._remember_saved_settings(committed)
        finally:
            if operation == "write":
                self.revision += 1

    def _remember_saved_settings(self, committed: str) -> None:
        """Keep the published Settings available while the new file cannot be read."""
        try:
            usable, _ignored = decode_runtime_settings_json(committed, self.settings_path)
        except SettingsValidationError:
            # A subsequent readable load can report any degraded file.
            self._last_loaded = None
        else:
            self._last_loaded = _SettingsVersion(json.dumps(usable))


def _settings_lock(path: Path) -> RLock:
    # Resolve directory aliases only: a save replaces the file's own entry.
    key = os.path.normcase(os.path.join(os.path.realpath(path.parent), path.name))
    with _SETTINGS_LOCKS_GUARD:
        lock = _SETTINGS_LOCKS.get(key)
        if lock is None:
            lock = RLock()
            _SETTINGS_LOCKS[key] = lock
        return lock
