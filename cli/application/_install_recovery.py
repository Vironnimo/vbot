"""Ownership and publication of the first package in an application directory."""

from __future__ import annotations

import hashlib
import json
import shutil
import stat
from dataclasses import asdict
from pathlib import Path
from typing import Any

from cli.application.packages import digest, validate_release
from cli.application.state import (
    ApplicationError,
    Installation,
    load_installation,
    read_json,
)
from core.utils.atomic import replace_path, sync_directory, write_new_bytes
from core.utils.file_status import is_link_status, stat_or_none

PENDING_NAME = ".install-pending"
_RECEIPT = "receipt.json"
_STAGE = "payload"


def _entry(path: Path) -> int | None:
    status = stat_or_none(path, follow_symlinks=False)
    if status is None:
        return None
    if is_link_status(status):
        raise ApplicationError("Application installation paths must not contain links or junctions")
    return status.st_mode


def _directory(path: Path) -> bool:
    mode = _entry(path)
    if mode is None:
        return False
    if not stat.S_ISDIR(mode):
        raise ApplicationError(f"Expected an application directory: {path.name}")
    return True


def _file(path: Path) -> bool:
    mode = _entry(path)
    if mode is None:
        return False
    if not stat.S_ISREG(mode):
        raise ApplicationError(f"Expected an application file: {path.name}")
    return True


def _unexpected() -> ApplicationError:
    return ApplicationError("The application destination is not empty")


def _inno_file(path: Path) -> bool:
    return (
        path.stem.startswith("unins")
        and path.stem[5:].isascii()
        and path.stem[5:].isdigit()
        and path.suffix.lower() in {".exe", ".dat", ".msg"}
    )


def _matches_prefix(source: Path, received: Path) -> bool:
    """Check bytes already written by an interrupted copy before touching them."""
    if received.stat(follow_symlinks=False).st_nlink != 1:
        return False
    with source.open("rb") as expected, received.open("rb") as existing:
        while block := existing.read(1024 * 1024):
            if expected.read(len(block)) != block:
                return False
    return True


def _verify_partial_tree(path: Path, source: Path) -> None:
    for entry in path.iterdir():
        original = source / entry.name
        mode = _entry(entry)
        if mode is None:
            raise _unexpected()
        if stat.S_ISDIR(mode) and _directory(original):
            _verify_partial_tree(entry, original)
        elif not (stat.S_ISREG(mode) and _file(original) and _matches_prefix(original, entry)):
            raise _unexpected()


def _copy_file(original: str, target: str) -> str:
    # Admission checked every surviving file before writing any of them.
    source, destination = Path(original), Path(target)
    written = stat_or_none(destination, follow_symlinks=False)
    if written is not None:
        if not _file(destination) or not _matches_prefix(source, destination):
            raise _unexpected()
        if written.st_size == source.stat().st_size:
            shutil.copystat(source, destination)
            return target
        destination.unlink()
    with source.open("rb") as incoming, destination.open("xb") as output:
        shutil.copyfileobj(incoming, output, 1024 * 1024)
    shutil.copystat(source, destination)
    return target


class FirstInstall:
    """An immutable receipt binds one resumable destination to a verified package."""

    def __init__(
        self, install: Installation, source: Path, manifest: dict[str, Any], *, deferred: bool
    ) -> None:
        self.install = install
        self.source = source
        self.root = install.root
        self.version_id: str = manifest["version_id"]
        self.destination = install.version(self.version_id)
        self.pending = self.root / PENDING_NAME
        self.receipt = self.pending / _RECEIPT
        self.staging = self.pending / _STAGE
        self.artifacts = self.pending / "artifacts"
        self.bootstrap_sources = {
            name: source / "runtime" / name
            for name in dict.fromkeys((install.bootstrap.name, "vBot.GUI.exe", "vBot.exe"))
            if _file(source / "runtime" / name)
        }
        if install.bootstrap.name not in self.bootstrap_sources:
            raise ApplicationError("Application bootstrap is missing")
        self.bootstrap_digests = {
            name: digest(path) for name, path in self.bootstrap_sources.items()
        }
        configuration = json.dumps(asdict(install), sort_keys=True, default=str)
        self.control_files = {
            "application.json": (
                json.dumps(install.to_record(), ensure_ascii=False, indent=2) + "\n"
            ).encode(),
            "active-version": (self.version_id + "\n").encode("ascii"),
        }
        self.record = {
            "schema_version": 1,
            "release": str(manifest.get("version", self.version_id))[:128],
            "version_id": self.version_id,
            "manifest_sha256": digest(source / "release.json"),
            "configuration_sha256": hashlib.sha256(configuration.encode()).hexdigest(),
            "deferred": deferred,
        }
        self.receipt_bytes = (json.dumps(self.record, ensure_ascii=False, indent=2) + "\n").encode()

    def _unfinished_receipt(self) -> bool:
        """A stop during receipt creation could not have copied any payload yet."""
        if any(entry.name != _RECEIPT for entry in self.pending.iterdir()):
            return False
        if not _file(self.receipt):
            return True
        status = self.receipt.stat(follow_symlinks=False)
        return (
            status.st_nlink == 1
            and status.st_size < len(self.receipt_bytes)
            and self.receipt_bytes.startswith(self.receipt.read_bytes())
        )

    def _read_receipt(self) -> bool:
        if not _file(self.receipt):
            if self._unfinished_receipt():
                return False
            raise ApplicationError("The first-install receipt is unavailable")
        try:
            record = read_json(self.receipt)
        except ApplicationError:
            if self._unfinished_receipt():
                return False
            raise
        if (
            type(record.get("schema_version")) is not int
            or type(record.get("deferred")) is not bool
            or record != self.record
        ):
            identity = record.get("version_id")
            selected = (
                identity if isinstance(identity, str) and identity.isprintable() else "original"
            )
            raise ApplicationError(
                "Retry the first installation with the original options and verified package "
                f"({selected[:128]}), or choose another application directory"
            )
        return True

    def inspect(self, *, verify_partial: bool = False) -> tuple[bool, bool]:
        """Return whether this receipt exists and whether its version is active."""
        if not _directory(self.root):
            return False, False
        reserved = _directory(self.pending)
        pending = reserved and self._read_receipt()
        recorded = _file(self.root / "application.json")
        if recorded:
            prior = load_installation(self.root)
            if not pending:
                raise ApplicationError(
                    f"An application is already installed at {prior.root}. "
                    "Use vbot update --package to update it"
                )
            if prior != self.install:
                raise ApplicationError("The pending application's configuration has changed")
        active_path = self.root / "active-version"
        active = _file(active_path)
        if active:
            try:
                active_bytes = active_path.read_bytes()
            except OSError as error:
                raise ApplicationError(
                    "The pending application's active version is unavailable"
                ) from error
            if not pending or not recorded or active_bytes != self.control_files["active-version"]:
                raise ApplicationError("The pending application's active version has changed")
        for entry in self.root.iterdir():
            if entry.name in self.bootstrap_sources:
                if not _file(entry) or digest(entry) != self.bootstrap_digests[entry.name]:
                    raise _unexpected()
            elif entry.name == ".operation.lock" or (
                (pending or not self.record["deferred"]) and _inno_file(entry)
            ):
                _file(entry)
            elif (reserved and entry.name == PENDING_NAME) or (
                pending and entry.name in {"versions", "application.json", "active-version"}
            ):
                continue
            elif active and entry.name == "logs" and _directory(entry):
                # The Autostart command logs to this directory before the outer
                # installer acknowledges completion. The journal never edits it.
                continue
            else:
                raise _unexpected()
        if pending:
            owned = {"receipt.json", "payload", "artifacts"}
            if any(entry.name not in owned for entry in self.pending.iterdir()):
                raise _unexpected()
            if _directory(self.destination.parent) and any(
                entry.name != self.version_id for entry in self.destination.parent.iterdir()
            ):
                raise _unexpected()
            if _directory(self.staging):
                if _directory(self.destination):
                    raise _unexpected()
                if verify_partial:
                    _verify_partial_tree(self.staging, self.source)
            if verify_partial and _directory(self.artifacts):
                for entry in self.artifacts.iterdir():
                    if not _file(entry):
                        raise _unexpected()
                    if entry.name in self.control_files:
                        expected = self.control_files[entry.name]
                        if len(expected) < entry.stat().st_size or not expected.startswith(
                            entry.read_bytes()
                        ):
                            raise _unexpected()
                    elif entry.name not in self.bootstrap_sources or not _matches_prefix(
                        self.bootstrap_sources[entry.name], entry
                    ):
                        raise _unexpected()
        return pending, active

    def reserve(self) -> None:
        self.pending.mkdir(mode=0o700, exist_ok=True)
        if not self._unfinished_receipt():
            raise _unexpected()
        self.receipt.unlink(missing_ok=True)
        write_new_bytes(self.receipt, self.receipt_bytes, mode=0o600)
        sync_directory(self.root)

    def publish_payload(self) -> None:
        if _directory(self.destination):
            self.verify_destination()
            return
        shutil.copytree(self.source, self.staging, dirs_exist_ok=True, copy_function=_copy_file)
        self.verify_destination(self.staging)
        self.destination.parent.mkdir(parents=True, exist_ok=True)
        self.staging.rename(self.destination)
        sync_directory(self.destination.parent)
        sync_directory(self.pending)

    def verify_destination(self, path: Path | None = None) -> None:
        destination = path if path is not None else self.destination
        if not _file(destination / "release.json") or (
            digest(destination / "release.json") != self.record["manifest_sha256"]
        ):
            raise ApplicationError("The pending payload does not match its verified package")
        validate_release(destination, shape=self.install.install_shape, access=self.install.access)

    def publish_bootstraps(self) -> None:
        # Write bootstrap bytes in the journal before publishing them. A retry
        # may overwrite its own partial copy, while the root name stays whole.
        for name, source in self.bootstrap_sources.items():
            target = self.root / name
            if _file(target):
                continue
            staged = self.artifacts / name
            self.artifacts.mkdir(exist_ok=True)
            _copy_file(str(source), str(staged))
            self._publish(staged, target)

    def publish_controls(self) -> None:
        for name, content in self.control_files.items():
            target = self.root / name
            if _file(target):
                continue
            staged = self.artifacts / name
            # The locked inspection verified any surviving partial write.
            staged.unlink(missing_ok=True)
            write_new_bytes(staged, content, mode=0o600 if name == "application.json" else None)
            self._publish(staged, target)

    def _publish(self, staged: Path, target: Path) -> None:
        if _file(target):
            raise _unexpected()
        replace_path(staged, target)
        sync_directory(self.root)
        sync_directory(self.artifacts)

    def finish(self) -> None:
        self.inspect(verify_partial=True)
        # Detach the entire validated journal as the single completion point.
        # A process stop afterward leaves only retired metadata inside it.
        completed = self.root / ".install-completed"
        if _entry(completed) is not None:
            raise _unexpected()
        replace_path(self.pending, completed)
        sync_directory(self.root)
        shutil.rmtree(completed, ignore_errors=True)
