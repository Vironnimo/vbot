"""Verify signed archives, release inventories and installed activation candidates."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import stat
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any

from cli.application._package_payload import (
    MAX_FILES,
    MAX_MANIFEST_BYTES,
    concurrently,
    relative_path,
    require_inventory,
)
from cli.application._windows_payload import read_protected_file
from cli.application.package_parts import SPLIT_PACKAGE_PROTOCOL, is_runtime_member
from cli.application.state import ApplicationError, contained, read_json, safe_id
from core.access.config import AccessConfig
from core.utils.file_status import is_link_status

if TYPE_CHECKING:
    from io import BufferedReader

#: The persisted Access Mode and request-authentication contract this updater admits.
SERVER_ACCESS_PROTOCOL = 1
#: Shared startup and rollback contract, present from the first supported target.
VERSION_SWITCH_PROTOCOL = 1
# CPython's bytecode cache files and the temporaries of its atomic cache writes.
_BYTECODE_CACHE = re.compile(r"[^/]+\.pyc(?:\.[0-9]+)?")
_LOGGER = logging.getLogger("vbot.application.packages")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MAX_PINNED_FILES = 32_768


def digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def digest_files(paths: Iterable[Path]) -> list[str]:
    """Return the SHA256 digests of ``paths`` in order."""
    return concurrently(digest, paths)


def verify_signature(archive: Path, signature: bytes, public_key: str) -> None:
    """Sign the archive SHA256 digest; verification never loads an untrusted archive."""
    if not public_key:
        raise ApplicationError("This installation has no trusted release signing key")
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key, validate=True))
        key.verify(
            base64.b64decode(signature.strip(), validate=True), bytes.fromhex(digest(archive))
        )
    except (ValueError, InvalidSignature) as exc:
        raise ApplicationError("Release signature verification failed") from exc


def _remove_bytecode_caches(root: Path, names: list[str]) -> None:
    """Delete caches a plain interpreter wrote; -B hosts would still load them."""
    for name in names:
        try:
            (root / name).unlink()
        except OSError as exc:
            raise ApplicationError(
                f"Could not remove the unverified bytecode cache {name} from the installed "
                "version; close programs that use this vBot version and retry"
            ) from exc
    for directory in {(root / name).parent for name in names}:
        with contextlib.suppress(OSError):
            directory.rmdir()
    _LOGGER.warning(
        "Removed %d unverified bytecode cache files from %s, first %s",
        len(names),
        root,
        min(names),
    )


def require_access_compatible_release(release: dict[str, Any], access: AccessConfig | None) -> None:
    """Refuse a new package that cannot guarantee the installation's login boundary."""
    if access is None or access.mode != "authenticated":
        return
    protocol = release.get("server_access_protocol")
    if type(protocol) is not int or protocol != SERVER_ACCESS_PROTOCOL:
        raise ApplicationError(
            "This package does not declare compatible server authentication support. "
            "It cannot replace a server in authenticated access mode. "
            "Choose a package that supports authenticated access."
        )


def require_version_switch_release(release: dict[str, Any]) -> None:
    """Admit only targets that implement the shared version-switch contract."""
    protocol = release.get("version_switch_protocol")
    if type(protocol) is not int or protocol != VERSION_SWITCH_PROTOCOL:
        raise ApplicationError(
            "This version does not support compatible version switching. "
            "Choose a release that declares version-switch support."
        )


def split_offered(release: dict[str, Any] | None) -> bool:
    protocol = None if release is None else release.get("split_package_protocol")
    return type(protocol) is int and protocol == SPLIT_PACKAGE_PROTOCOL


def release_files(
    release: dict[str, Any],
    *,
    shape: str | None,
    platform: str | None,
    access: AccessConfig | None,
) -> dict[str, str]:
    if release.get("schema_version") != 1 or type(release.get("bootstrap_protocol")) is not int:
        raise ApplicationError("Unsupported release manifest")
    if release["bootstrap_protocol"] != 1:
        raise ApplicationError("Release requires an incompatible application bootstrap")
    require_access_compatible_release(release, access)
    safe_id(release.get("version_id"))
    if shape is not None and release.get("install_shape") != shape:
        raise ApplicationError("Release does not match the installed application shape")
    if platform is not None and release.get("platform") != platform:
        raise ApplicationError("Release is built for a different platform")
    inventory = release.get("files")
    if not isinstance(inventory, dict) or not inventory or len(inventory) > MAX_FILES:
        raise ApplicationError("Release file inventory is missing or invalid")
    files: dict[str, str] = {}
    folded: set[str] = set()
    for name, expected in inventory.items():
        if not isinstance(name, str) or not name.startswith(("app/", "runtime/")):
            raise ApplicationError("Unexpected release payload root")
        relative_path(name)
        if name.casefold() in folded:
            raise ApplicationError("Case-colliding release filenames")
        folded.add(name.casefold())
        if not isinstance(expected, str) or not _SHA256.fullmatch(expected):
            raise ApplicationError(f"Release file verification failed: {name}")
        files[name] = expected
    directories: dict[str, str] = {}
    for name in files:
        directory = name.rpartition("/")[0]
        while directory:
            key = directory.casefold()
            prior = directories.get(key)
            if key in folded or (prior is not None and prior != directory):
                raise ApplicationError("Conflicting release file and directory names")
            if prior is not None:
                break
            directories[key] = directory
            directory = directory.rpartition("/")[0]
    required = {"app/cli/main.py", "app/pyproject.toml"}
    if release.get("install_shape") != "desktop-client":
        required |= {"app/server/main.py", "app/webui/dist/index.html"}
    if not required <= files.keys():
        raise ApplicationError("Release is missing required application entrypoints")
    return files


def runtime_executables(release: dict[str, Any], files: dict[str, str]) -> set[str] | None:
    platform = release.get("platform")
    if (
        not split_offered(release)
        or not isinstance(platform, str)
        or not platform.startswith("linux-")
    ):
        return None
    names = release.get("runtime_executables")
    if not isinstance(names, list) or len(names) > len(files):
        raise ApplicationError("Release executable runtime inventory is missing or invalid")
    executables: set[str] = set()
    for name in names:
        if (
            not isinstance(name, str)
            or name not in files
            or not is_runtime_member(name)
            or name in executables
        ):
            raise ApplicationError("Release executable runtime inventory is invalid")
        executables.add(name)
    if "runtime/bin/python3" not in executables:
        raise ApplicationError("Release Python runtime must be executable")
    return executables


def validate_release(
    root: Path,
    *,
    shape: str | None = None,
    platform: str | None = None,
    remove_bytecode_caches: bool = False,
    access: AccessConfig | None = None,
    verification: ActivationVerification | None = None,
) -> dict[str, Any]:
    """Verify a release's exact payload against its manifest inventory.

    Installed versions opt into removing `__pycache__` bytecode absent from the
    inventory, which running their python.exe directly writes; payloads being
    built or staged stay exact.
    """
    if verification is not None:
        return verification.verify(
            root,
            shape=shape,
            platform=platform,
            access=access,
            remove_bytecode_caches=remove_bytecode_caches,
        )
    release = read_json(contained(root, "release.json"), limit=MAX_MANIFEST_BYTES)
    files = release_files(release, shape=shape, platform=platform, access=access)
    _verify_release_payload(root, release, files, remove_bytecode_caches=remove_bytecode_caches)
    return release


def _verify_release_payload(
    root: Path,
    release: dict[str, Any],
    files: dict[str, str],
    *,
    remove_bytecode_caches: bool,
    protected: ExitStack | None = None,
) -> None:
    actual = payload_paths(
        root,
        set(files) | {"release.json"},
        executables=runtime_executables(release, files),
        remove_bytecode_caches=remove_bytecode_caches,
    )
    paths = (actual[name] for name in files)
    if protected is None:
        digests = digest_files(paths)
    else:
        lock = Lock()

        def retain(close: Callable[[], None]) -> None:
            with lock:
                protected.callback(close)

        def hash_file(file: BufferedReader) -> str:
            return hashlib.file_digest(file, "sha256").hexdigest()

        def verify(path: Path) -> str:
            try:
                return read_protected_file(path, hash_file, retain)
            except OSError as exc:
                name = path.relative_to(root).as_posix()
                raise ApplicationError(f"Could not read release file: {name}") from exc

        digests = concurrently(verify, paths)
    for name, actual_digest in zip(files, digests, strict=True):
        if actual_digest != files[name]:
            raise ApplicationError(f"Release file verification failed: {name}")


def manifest(content: bytes) -> dict[str, Any]:
    if len(content) > MAX_MANIFEST_BYTES:
        raise ApplicationError("Application record is too large: release.json")
    try:
        value = json.loads(content.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ApplicationError("Cannot read application record: release.json") from exc
    if not isinstance(value, dict):
        raise ApplicationError("Application record must be an object: release.json")
    return value


def _read_manifest(path: Path, protected: ExitStack | None = None) -> bytes:
    def read(file: BufferedReader) -> bytes:
        return file.read(MAX_MANIFEST_BYTES + 1)

    try:
        if protected is not None:
            return read_protected_file(path, read, protected.callback)
        with path.open("rb") as handle:
            return read(handle)
    except OSError as exc:
        raise ApplicationError("Cannot read application record: release.json") from exc


def _require_manifest(expected_sha256: str | None, actual_sha256: str) -> None:
    if expected_sha256 is not None and expected_sha256 != actual_sha256:
        raise ApplicationError("The prepared update's manifest changed after verification")


def read_bound_manifest(root: Path, expected_sha256: str) -> dict[str, Any]:
    """Read only the manifest bytes already bound to this prepared operation."""
    content = _read_manifest(contained(root, "release.json"))
    _require_manifest(expected_sha256, hashlib.sha256(content).hexdigest())
    return manifest(content)


@dataclass(slots=True)
class ActivationVerification:
    """Bind the exact manifest and keep fully hashed Windows files protected."""

    manifest_sha256: str | None = None
    release: dict[str, Any] | None = None
    notes_expected: bool = False
    protected_files: ExitStack | None = None

    def require_manifest(self, manifest_sha256: str) -> None:
        _require_manifest(self.manifest_sha256, manifest_sha256)

    def verify(
        self,
        root: Path,
        *,
        shape: str | None,
        platform: str | None = None,
        access: AccessConfig | None = None,
        remove_bytecode_caches: bool = False,
    ) -> dict[str, Any]:
        path = contained(root, "release.json")
        held = self.protected_files if os.name == "nt" else None
        with ExitStack() as opened:
            content = _read_manifest(path, opened if held is not None else None)
            manifest_sha256 = hashlib.sha256(content).hexdigest()
            self.require_manifest(manifest_sha256)
            release = manifest(content)
            files = release_files(release, shape=shape, platform=platform, access=access)
            _verify_release_payload(
                root,
                release,
                files,
                remove_bytecode_caches=remove_bytecode_caches,
                protected=opened if held is not None and len(files) <= _MAX_PINNED_FILES else None,
            )
            if held is not None:
                # The new check reads the live names. Only release the old
                # handles once the new ones own protection.
                held.close()
                held.callback(opened.pop_all().close)
        self.manifest_sha256 = manifest_sha256
        self.release = release
        return release


def payload_paths(
    root: Path,
    expected: set[str],
    *,
    executables: set[str] | None,
    remove_bytecode_caches: bool = False,
) -> dict[str, Path]:
    actual: dict[str, Path] = {}
    caches: list[str] = []
    pending = [root]
    # Inspect each entry once without following links. Re-resolving every ancestor
    # for every file dominated verification time on Windows.
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                # Cloud-file placeholders are reparse points too, but ordinary files.
                if is_link_status(info):
                    raise ApplicationError("Release payload contains a link")
                path = Path(entry.path)
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif stat.S_ISREG(info.st_mode):
                    name = path.relative_to(root).as_posix()
                    if (
                        remove_bytecode_caches
                        and name not in expected
                        and path.parent.name == "__pycache__"
                        and _BYTECODE_CACHE.fullmatch(entry.name)
                    ):
                        caches.append(name)
                    else:
                        if (
                            executables is not None
                            and is_runtime_member(name)
                            and bool(info.st_mode & 0o111) != (name in executables)
                        ):
                            raise ApplicationError(
                                f"Release executable mode does not match: {name}"
                            )
                        actual[name] = path
                else:
                    raise ApplicationError("Release payload contains special files")
    if caches:
        _remove_bytecode_caches(root, caches)
    require_inventory(expected, set(actual))
    return actual
