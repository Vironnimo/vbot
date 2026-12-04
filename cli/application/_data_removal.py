"""The installation's durable intent to retire and clean up one exact data tree."""

from __future__ import annotations

import hashlib
import os
import stat
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from cli.application.state import ApplicationError, contained, read_json, write_json
from core.utils.atomic import sync_directory
from core.utils.directory_identity import directory_identity
from core.utils.file_status import exists_strict, is_link_status, stat_or_none


def _uninstall_receipt(root: Path) -> Path:
    key = hashlib.sha256(os.fsencode(os.path.normcase(root.name))).hexdigest()
    return contained(root.parent, f".vbot-uninstall-{key}.json")


def _stored_identity(value: object) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 3
        and all(type(item) is int for item in value[:2])
        and (value[2] is None or type(value[2]) is int)
    )


def finished_data_removal(root: Path, *, previous_install: bool = False) -> bool | None:
    """Whether --all already finished its data phase, even after partial app deletion."""
    path = _uninstall_receipt(root)
    if not exists_strict(path):
        return None
    record = read_json(path, limit=16_384)
    removed = record.get("data_removed")
    identity = record.get("root_identity")
    prior_versions = record.get("versions_identity")
    if (
        record.get("schema_version") != 1
        or record.get("installation") != str(root)
        or not _stored_identity(identity)
        or "versions_identity" not in record
        or (prior_versions is not None and not _stored_identity(prior_versions))
        or not isinstance(removed, bool)
    ):
        raise ApplicationError("Invalid full uninstall receipt; data removal refused")
    if not previous_install:
        current = _identity(root)
        if current is None or identity != list(current):
            return None
        # An older installer can reuse an empty root without knowing this receipt.
        # Normal updates retain versions/; partial uninstall may already have removed it.
        versions = _identity(root / "versions")
        if versions is not None and prior_versions != list(versions):
            return None
    return removed


def finish_data_removal(root: Path, removed: bool) -> None:
    # This external record can only suppress deletion. It never names any target
    # for recursive cleanup and survives both Linux rmtree and the native uninstaller.
    write_json(
        _uninstall_receipt(root),
        {
            "schema_version": 1,
            "installation": str(root),
            "root_identity": _identity(root),
            "versions_identity": _identity(root / "versions"),
            "data_removed": removed,
        },
    )


def forget_finished_uninstall(root: Path) -> None:
    """Only a first installation admitted to this root creates a new incarnation."""
    if finished_data_removal(root, previous_install=True) is not None:
        _uninstall_receipt(root).unlink()
        sync_directory(root.parent)


def _identity(path: Path) -> tuple[int, int, int | None] | None:
    status = stat_or_none(path, follow_symlinks=False)
    if status is None:
        return None
    if is_link_status(status) or not stat.S_ISDIR(status.st_mode) or not status.st_ino:
        raise ApplicationError(f"Cannot identify the directory selected for data removal: {path}")
    return directory_identity(path, status)


@dataclass
class DataRemoval:
    record: Path
    source: Path
    quarantine: Path
    identity: tuple[int, int, int | None]
    mode: str
    restart: bool
    detached: bool
    emptied: bool = False

    @classmethod
    def pending(cls, root: Path, data: Path | None, mode: str) -> DataRemoval | None:
        record = contained(root, "data-removal.json")
        if not exists_strict(record):
            return None
        obj = read_json(record, limit=16_384)
        if data is None or obj.get("data") != str(data):
            raise ApplicationError(
                "An interrupted data removal names a different directory. "
                "Resume the original uninstall command."
            )
        saved_mode = obj.get("mode")
        nonce = obj.get("id")
        device, inode = obj.get("device"), obj.get("inode")
        birthtime = obj.get("birthtime")
        emptied = obj.get("emptied", False)
        restart, detached = obj.get("restart"), obj.get("detached")
        if (
            obj.get("schema_version") != 1
            or saved_mode not in ("data-only", "all")
            or (saved_mode == "all" and restart)
            or not isinstance(nonce, str)
            or len(nonce) != 32
            or any(c not in "0123456789abcdef" for c in nonce)
            or type(device) is not int
            or type(inode) is not int
            or (birthtime is not None and type(birthtime) is not int)
            or inode <= 0
            or not isinstance(restart, bool)
            or not isinstance(detached, bool)
            or not isinstance(emptied, bool)
            or (emptied and (not detached or birthtime is not None))
        ):
            raise ApplicationError("Invalid installation data removal record")
        quarantine = data.parent / f".vbot-removed-{nonce}"
        if data == quarantine or root.is_relative_to(quarantine):
            raise ApplicationError("Invalid installation data removal destination")
        if saved_mode != mode:
            if mode == "app-only" and _identity(quarantine) is None:
                # No retired data awaits deletion. Preserving data is always
                # possible if an earlier request was refused before the move.
                return None
            raise ApplicationError(
                f"Resume the interrupted removal with vbot uninstall --{saved_mode} --yes."
            )
        return cls(
            record, data, quarantine, (device, inode, birthtime), mode, restart, detached, emptied
        )

    @classmethod
    def begin(cls, root: Path, data: Path, mode: str, *, restart: bool) -> DataRemoval | None:
        identity = _identity(data)
        if identity is None:
            return None
        quarantine = data.parent / f".vbot-removed-{uuid.uuid4().hex}"
        if exists_strict(quarantine, follow_symlinks=False):
            raise ApplicationError("The selected data removal destination is already occupied")
        removal = cls(
            contained(root, "data-removal.json"), data, quarantine, identity, mode, restart, False
        )
        if identity[2] is None:
            # Some filesystems recycle an inode without exposing birth time. The
            # random receipt name moves with the selected directory in that case.
            with removal._owner_marker(data).open("xb") as handle:
                os.fsync(handle.fileno())
            sync_directory(data)
        removal._save()
        return removal

    def _save(self) -> None:
        write_json(
            self.record,
            {
                "schema_version": 1,
                "data": str(self.source),
                "id": self.quarantine.name.removeprefix(".vbot-removed-"),
                "device": self.identity[0],
                "inode": self.identity[1],
                "birthtime": self.identity[2],
                "mode": self.mode,
                "restart": self.restart,
                "detached": self.detached,
                "emptied": self.emptied,
            },
        )

    def _owner_marker(self, root: Path) -> Path:
        return root / (self.quarantine.name + ".owner")

    def _require_owner_marker(self, root: Path) -> None:
        if self.identity[2] is None:
            status = stat_or_none(self._owner_marker(root), follow_symlinks=False)
            if status is None or is_link_status(status) or not stat.S_ISREG(status.st_mode):
                raise ApplicationError(
                    f"The directory's removal mark is missing or invalid; cleanup refused: {root}"
                )

    def moved(self) -> bool:
        identity = _identity(self.quarantine)
        if identity is not None and identity != self.identity:
            raise ApplicationError("The quarantined directory has changed; data removal stopped")
        if identity is not None and not self.emptied:
            self._require_owner_marker(self.quarantine)
        if self.detached or identity is not None:
            return True
        self._require_original_source()
        return False

    def _require_original_source(self) -> None:
        if _identity(self.source) != self.identity:
            raise ApplicationError("The selected data directory changed before removal")
        self._require_owner_marker(self.source)

    def detach(self) -> None:
        from core.utils.server_control import offline_data_removal

        # If the process died just after rename, its exact tree is already in
        # quarantine. A new server may now own the original address.
        if not self.moved():
            try:
                with offline_data_removal(self.source):
                    self._require_original_source()
                    if exists_strict(self.quarantine, follow_symlinks=False):
                        raise ApplicationError("The data removal destination is already occupied")
                    self.source.rename(self.quarantine)
                    sync_directory(self.source.parent)
            except OSError as exc:
                raise ApplicationError(
                    f"Application data removal could not retire the data: {exc}"
                ) from exc
        if not self.detached:
            self.detached = True
            self._save()

    def restarted(self) -> None:
        self.restart = False
        self._save()

    def _finish_marked_tree(self) -> None:
        from core.utils.tree_move import remove_tree

        marker = self._owner_marker(self.quarantine)
        if not self.emptied:
            self._require_owner_marker(self.quarantine)
            for child in self.quarantine.iterdir():
                if child != marker:
                    remove_tree(child, within=self.quarantine)
            sync_directory(self.quarantine)
            self.emptied = True
            self._save()
        # Once all content is durably gone, even a crash after unlinking the
        # mark resumes only a nonrecursive rmdir. It always refuses new contents.
        if exists_strict(marker, follow_symlinks=False):
            self._require_owner_marker(self.quarantine)
            marker.unlink()
        self.quarantine.rmdir()

    def finish(self, remove: Callable[[Path], None]) -> None:
        if not self.detached:
            raise ApplicationError("Cannot clean up data before its retirement was recorded")
        identity = _identity(self.quarantine)
        if identity is not None:
            if identity != self.identity:
                raise ApplicationError("The quarantined directory has changed; cleanup stopped")
            try:
                if self.identity[2] is None:
                    self._finish_marked_tree()
                else:
                    remove(self.quarantine)
                sync_directory(self.source.parent)
            except OSError as exc:
                raise ApplicationError(
                    f"Data was retired but cleanup is incomplete. Retry vbot uninstall "
                    f"--{self.mode} --yes: {exc}"
                ) from exc
        # Full uninstall takes this receipt with the installation. If its final
        # removal fails, retry must still recognize that it already removed data.
        if self.mode == "data-only":
            self.record.unlink()
            sync_directory(self.record.parent)
