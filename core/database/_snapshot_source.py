"""Content evidence for reusing an offline snapshot of an unchanged data directory."""

from __future__ import annotations

import hashlib
import json
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

import core.json_documents as json_documents
from core.database._snapshot_verification import _sha256
from core.database.errors import DatabaseUnavailableError
from core.database.marker import marker_path, read_marker
from core.database.spec import canonical_relative_path

SNAPSHOT_DATABASE_SUFFIXES = ("", "-wal", "-journal")


class _SourceFile(NamedTuple):
    size: int
    modified_ns: int
    changed_ns: int
    mode: int
    inode: int


type SourceState = dict[str, _SourceFile | None]


def _state(data_dir: Path) -> SourceState:
    marker = read_marker(data_dir)
    paths = {marker_path(data_dir).relative_to(data_dir).as_posix()}
    journals: set[str] = set()
    for name in marker.databases if marker is not None else ():
        relative = canonical_relative_path(name).as_posix()
        paths.add(relative)
        journals.update(relative + suffix for suffix in SNAPSHOT_DATABASE_SUFFIXES[1:])
    paths.update(journals)
    paths.update(json_documents.snapshot_document_paths(data_dir))
    result: SourceState = {}
    for relative in sorted(paths):
        try:
            status = (data_dir / relative).stat()
        except FileNotFoundError:
            if relative not in journals:
                raise
            result[relative] = None
            continue
        result[relative] = (
            None
            if relative in journals and status.st_size == 0
            else _SourceFile(
                status.st_size,
                status.st_mtime_ns,
                status.st_ctime_ns,
                stat.S_IMODE(status.st_mode),
                status.st_ino,
            )
        )
    return result


@dataclass(frozen=True)
class OfflineSnapshotSource:
    """Source metadata read under the snapshot operation lock."""

    state: SourceState
    layout: str

    def content_fingerprint(
        self, data_dir: Path, *, cancelled: Callable[[], bool] | None = None
    ) -> str:
        """Hash the source to prove equality when its layout permits reuse."""
        contents = {
            relative: None
            if status is None
            else (_sha256(data_dir / relative, cancelled=cancelled), status.mode)
            for relative, status in self.state.items()
        }
        # Keep the byte evidence comparable with fingerprint-only manifests.
        fingerprint = _digest("offline-source-v1", contents)
        self.require_unchanged(data_dir)
        return fingerprint

    def document_modes(self) -> dict[str, int]:
        return {
            path: status.mode
            for path, status in self.state.items()
            if status is not None and json_documents.is_snapshot_document_path(path)
        }

    def require_unchanged(self, data_dir: Path) -> None:
        if self.state != _state(data_dir):
            raise DatabaseUnavailableError(
                "the data changed while the offline snapshot was checked"
            )


def _digest(version: str, entries: object) -> str:
    payload = [version, sorted(json_documents.SNAPSHOT_DOCUMENTS.values()), entries]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def read_offline_source(data_dir: Path) -> OfflineSnapshotSource:
    """Record the live layout without reading database or journal contents.

    Paths, lengths and modes can disqualify a prior snapshot for reuse.
    Empty journals and absent journals both hold no data. SQLite shared-memory
    files are coordination state and are never restored.
    """
    state = _state(data_dir)
    layout = {
        relative: None if status is None else (status.size, status.mode)
        for relative, status in state.items()
    }
    return OfflineSnapshotSource(state, _digest("offline-source-layout-v1", layout))
