"""Lifetime of immutable SSH repository inputs and paths derived by source parsers."""

from __future__ import annotations

import os
import re
import shutil
import weakref
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO, Self, override

from core.utils.file_lock import acquire_file_lock


def remove_unleased_legacy_workspaces(parent: Path) -> None:
    """Only the stopped-server format converter may discard pre-lease scratch trees."""
    for candidate in parent.glob("ssh-project-*"):
        if (
            re.fullmatch(r"ssh-project-[a-z0-9_]{8}", candidate.name) is None
            or candidate.is_symlink()
            or candidate.is_junction()
            or not candidate.is_dir()
        ):
            continue
        # The old Store wrote only SHA-256 snapshots and pending tmp stages.
        try:
            if all(
                re.fullmatch(r"[0-9a-f]{64}|tmp[a-z0-9_]{8}", child.name)
                for child in candidate.iterdir()
            ):
                shutil.rmtree(candidate, ignore_errors=True)
        except OSError:
            continue


class SnapshotWorkspace:
    """A process-owned directory. An OS lease distinguishes running readers from crashes."""

    def __init__(self, parent: Path) -> None:
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Serializing creation and cleanup prevents a second Store from mistaking
        # a newly created tree for a crashed one before it acquires its lease.
        with (parent / ".ssh-project-cache.lock").open("ab") as guard:
            acquire_file_lock(guard.fileno(), blocking=True)
            for stale in parent.glob("ssh-project-v2-*"):
                try:
                    if stale.is_symlink() or stale.is_junction() or not stale.is_dir():
                        continue
                    with (stale / ".owner").open("ab") as marker:
                        acquire_file_lock(marker.fileno())
                except OSError:
                    continue
                shutil.rmtree(stale, ignore_errors=True)
            temp = TemporaryDirectory(
                prefix="ssh-project-v2-", dir=parent, ignore_cleanup_errors=True
            )
            self.root = Path(temp.name).resolve()
            marker = (self.root / ".owner").open("ab")
            try:
                acquire_file_lock(marker.fileno())
            except BaseException:
                marker.close()
                temp.cleanup()
                raise
        self._cleanup = weakref.finalize(self, _release_workspace, marker, temp)


def _release_workspace(marker: BinaryIO, temp: TemporaryDirectory[str]) -> None:
    marker.close()
    temp.cleanup()


class Snapshot:
    """Keep both the immutable directory and its process lease alive for all readers."""

    def __init__(
        self,
        workspace: SnapshotWorkspace,
        temporary: TemporaryDirectory[str],
        *,
        ssh_host: str,
        windows_target: bool,
        folder_aliases: dict[str, str],
        rule_sources_changed: Callable[[set[str]], bool],
    ) -> None:
        self.workspace = workspace
        self.temporary = temporary
        self.ssh_host = ssh_host
        self.windows_target = windows_target
        self.folder_aliases = folder_aliases
        self.rule_sources_changed = rule_sources_changed

    def path(self) -> SnapshotPath:
        path = SnapshotPath(self.temporary.name) / "repository"
        path.snapshot = self
        return path


class SnapshotPath(Path):
    """A parser's Path and its derived paths hold the same snapshot lease."""

    snapshot: Snapshot | None = None

    @override
    def with_segments(self, *pathsegments: str | os.PathLike[str]) -> Self:
        path = super().with_segments(*pathsegments)
        path.snapshot = self.snapshot
        return path

    def __deepcopy__(self, memo: dict[int, object]) -> Self:
        return self
