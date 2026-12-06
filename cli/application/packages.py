"""Authenticated, bounded release extraction into immutable version directories."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from itertools import batched
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any

from cli.application import _ntfs_revision
from cli.application._package_payload import (
    MAX_FILES,
    MAX_MANIFEST_BYTES,
    MAX_PAYLOAD_BYTES,
    PackageWriteError,
    concurrently,
    copy_runtime,
    relative_path,
    require_inventory,
    unpack_files,
    unpack_manifest,
    zip_members,
)
from cli.application._payload_receipt import PayloadReceipt
from cli.application.package_parts import SPLIT_PACKAGE_PROTOCOL, is_runtime_member, part_name
from cli.application.state import (
    CHANNEL_DOWNLOADS,
    RELEASE_TAG_DOWNLOADS,
    ApplicationError,
    Installation,
    contained,
    current_platform,
    normalize_release_version,
    package_name,
    read_json,
    safe_id,
)
from core.access.config import AccessConfig
from core.utils import changelog
from core.utils.atomic import atomic_write_text
from core.utils.file_status import exists_strict, is_link_status
from core.utils.timestamps import parse_timestamp
from core.utils.tls import ssl_context_for

if TYPE_CHECKING:
    import httpx

    from cli.application._ntfs_revision import Revision

MAX_ARCHIVE_BYTES = 4 * 1024**3
RELEASE_STAGING_PREFIX = "release-"
#: The persisted Access Mode and request-authentication contract this updater admits.
SERVER_ACCESS_PROTOCOL = 1
#: Shared startup and rollback contract, present from the first supported target.
VERSION_SWITCH_PROTOCOL = 1
#: Published beside the packages of a release; names the version they contain so an
#: update can skip a download when that version is already active.
RELEASE_IDENTITY_ASSET = "vbot-release.json"
#: Every installed updater refuses a larger identity; ``scripts/release_assets.py``
#: keeps the published one, asset digests included, within it.
MAX_IDENTITY_BYTES = 4096
# CPython's bytecode cache files and the temporaries of its atomic cache writes.
_BYTECODE_CACHE = re.compile(r"[^/]+\.pyc(?:\.[0-9]+)?")
_LOGGER = logging.getLogger("vbot.application.packages")
# The numeric release part of a version (`0.4.25` of `0.4.25` or `1.1.0.dev3`).
_RELEASE_NUMBERS = re.compile(r"[0-9]+(?:\.[0-9]+)*")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_NTFS_VERIFICATION_WORKERS = 4
_MAX_PINNED_FILES = 32_768


class ReleaseOfferChangedError(ApplicationError):
    """A different release appeared after the caller reviewed the update."""


class OlderReleaseError(ApplicationError):
    """The update channel offers a version that is not newer than the active one."""


def version_label(manifest: dict[str, Any]) -> str:
    """Distinguish builds sharing a release version, such as main builds, by revision."""
    version = manifest.get("version")
    label = version if isinstance(version, str) and version else "unknown version"
    label = "".join(character for character in label[:100] if character.isprintable())
    revision = manifest.get("revision")
    if (
        isinstance(revision, str)
        and len(revision) == 40
        and all(character in "0123456789abcdef" for character in revision)
    ):
        label += f" ({revision[:8]})"
    return label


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


def _require_selected_release(release: dict[str, Any], version: str) -> None:
    require_version_switch_release(release)
    if release.get("channel") != "release" or release.get("version") != version:
        raise ApplicationError(f"The package does not contain the selected release {version}.")


def _require_matching_identity(release: dict[str, Any], identity: dict[str, Any]) -> None:
    if any(
        release.get(name) != identity.get(name)
        for name in ("version_id", "version", "revision", "channel", "committed_at")
    ):
        raise ApplicationError("The signed package does not match its release identity.")


def _release_files(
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


def _runtime_executables(release: dict[str, Any], files: dict[str, str]) -> set[str] | None:
    platform = release.get("platform")
    if (
        not _split_offered(release)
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
    files = _release_files(release, shape=shape, platform=platform, access=access)
    actual = _payload_paths(
        root,
        set(files) | {"release.json"},
        executables=_runtime_executables(release, files),
        remove_bytecode_caches=remove_bytecode_caches,
    )
    _verify_digests(files, actual)
    return release


def _verify_digests(files: dict[str, str], actual: dict[str, Path]) -> None:
    digests = digest_files(actual[name] for name in files)
    for name, actual_digest in zip(files, digests, strict=True):
        if actual_digest != files[name]:
            raise ApplicationError(f"Release file verification failed: {name}")


def _manifest(content: bytes) -> dict[str, Any]:
    if len(content) > MAX_MANIFEST_BYTES:
        raise ApplicationError("Application record is too large: release.json")
    try:
        value = json.loads(content.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ApplicationError("Cannot read application record: release.json") from exc
    if not isinstance(value, dict):
        raise ApplicationError("Application record must be an object: release.json")
    return value


def _read_manifest(path: Path, file: _ntfs_revision.NtfsFile | None = None) -> bytes:
    try:
        if file is not None:
            return file.read(MAX_MANIFEST_BYTES + 1)
        with path.open("rb") as handle:
            return handle.read(MAX_MANIFEST_BYTES + 1)
    except OSError as exc:
        raise ApplicationError("Cannot read application record: release.json") from exc


def _require_manifest(expected_sha256: str | None, actual_sha256: str) -> None:
    if expected_sha256 is not None and expected_sha256 != actual_sha256:
        raise ApplicationError("The prepared update's manifest changed after verification")


def read_bound_manifest(root: Path, expected_sha256: str) -> dict[str, Any]:
    """Read only the manifest bytes already bound to this prepared operation."""
    content = _read_manifest(contained(root, "release.json"))
    _require_manifest(expected_sha256, hashlib.sha256(content).hexdigest())
    return _manifest(content)


def _verify_payload_file(
    path: Path,
    expected: str,
    *,
    anchor: Revision,
    previous: Revision | None,
    retain: Callable[[_ntfs_revision.NtfsFile, Revision], None] | None = None,
) -> tuple[bool, Revision | None]:
    file = _ntfs_revision.open_file(path)
    try:
        if (
            file is not None
            and (revision := file.revision()) is not None
            and revision[0] == anchor[0]
        ):
            verified = previous == revision or file.digest(revision[4]) == expected
            if verified and retain is not None:
                retain(file, revision)
                file = None  # The activation worker owns this handle until startup settles.
            return verified, revision
    finally:
        if file is not None:
            file.close()
    return digest(path) == expected, None


@dataclass(slots=True)
class ActivationVerification:
    """Keep the exact manifest binding and checked NTFS evidence through activation."""

    manifest_sha256: str | None = None
    receipt: PayloadReceipt | None = None
    release: dict[str, Any] | None = None
    collect_receipt: bool = False
    hold_files: bool = False
    notes_expected: bool = False
    _held: dict[str, tuple[_ntfs_revision.NtfsFile, Revision]] = field(default_factory=dict)
    _held_lock: Lock = field(default_factory=Lock)

    def close(self) -> None:
        for handle, _ in self._held.values():
            handle.close()
        self._held.clear()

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
        freshly_staged: bool = False,
    ) -> dict[str, Any]:
        path = contained(root, "release.json")
        boot = _ntfs_revision.boot_identity() if self.collect_receipt or self.receipt else None
        with (
            _ntfs_revision.open_ntfs_file(path) if boot else contextlib.nullcontext()
        ) as anchor_file:
            volume = anchor_file.local_volume() if anchor_file is not None else None
            journal = anchor_file.journal() if anchor_file is not None and volume else None
            anchor = anchor_file.revision() if anchor_file is not None and journal else None
            content = _read_manifest(path, anchor_file if anchor is not None else None)
            manifest_sha256 = hashlib.sha256(content).hexdigest()
            self.require_manifest(manifest_sha256)
            release = _manifest(content)
            files = _release_files(release, shape=shape, platform=platform, access=access)
            receipt = None
            if anchor is not None or not freshly_staged:

                def inventory() -> dict[str, Path]:
                    return _payload_paths(
                        root,
                        set(files) | {"release.json"},
                        executables=_runtime_executables(release, files),
                        remove_bytecode_caches=remove_bytecode_caches,
                    )

                actual = inventory()
                if (
                    anchor is None
                    or boot is None
                    or anchor_file is None
                    or volume is None
                    or journal is None
                ):
                    _verify_digests(files, actual)
                else:
                    prior = self.receipt
                    known = (
                        prior.files
                        if prior is not None
                        and prior.boot == boot
                        and prior.volume == volume
                        and prior.manifest_sha256 == manifest_sha256
                        and prior.anchor == anchor
                        and journal.covers(prior.journal_id, prior.journal_watermark)
                        else {}
                    )
                    held = self._matching_held(actual, known, volume=volume, serial=anchor[0])
                    remaining = (
                        files
                        if not held
                        else {name: digest for name, digest in files.items() if name not in held}
                    )
                    revisions = (
                        self._verify_payload(
                            remaining,
                            actual,
                            anchor,
                            known,
                            retain=self.hold_files
                            and not self._held
                            and len(files) <= _MAX_PINNED_FILES,
                        )
                        if held is not None
                        else {}
                    )
                    # Check the real journal ID and watermark again. A restamp
                    # need not change existing per-file USNs.
                    after = anchor_file.journal()
                    if (
                        held is None
                        or after is None
                        or not after.covers(journal.id, journal.next_usn)
                        or anchor_file.revision() != anchor
                    ):
                        self.close()
                        _verify_digests(files, inventory() if held is None else actual)
                    elif after.lowest_valid_usn <= anchor[2] < after.next_usn:
                        revisions = {
                            name: revision
                            for name, revision in revisions.items()
                            if after.lowest_valid_usn <= revision[2] < after.next_usn
                        }
                        if revisions:
                            receipt = PayloadReceipt(
                                boot,
                                volume,
                                after.id,
                                after.next_usn,
                                manifest_sha256,
                                anchor,
                                revisions,
                            )
        self.manifest_sha256 = manifest_sha256
        self.release = release
        self.receipt = receipt
        return release

    def _matching_held(
        self, actual: dict[str, Path], known: dict[str, Revision], *, volume: str, serial: int
    ) -> set[str] | None:
        if not self._held or not known:
            return set()
        by_directory: dict[Path, dict[str, tuple[str, str | None]]] = {}
        for name, path in actual.items():
            pinned = self._held.get(name)
            revision = known.get(name)
            file_id = (
                revision[1] if revision is not None and pinned and pinned[1] == revision else None
            )
            by_directory.setdefault(path.parent, {})[path.name] = (name, file_id)
        # A POSIX-style replacement can unbind the old inode from its name
        # while its protected handle still exists. Recheck each live name/ID.
        return _ntfs_revision.matching_directory_files(by_directory, volume=volume, serial=serial)

    def _verify_payload(
        self,
        files: dict[str, str],
        actual: dict[str, Path],
        anchor: Revision,
        known: dict[str, Revision],
        *,
        retain: bool,
    ) -> dict[str, Revision]:
        def verify_file(name: str) -> tuple[bool, Revision | None]:
            def keep(file: _ntfs_revision.NtfsFile, revision: Revision) -> None:
                with self._held_lock:
                    self._held[name] = file, revision

            return _verify_payload_file(
                actual[name],
                files[name],
                anchor=anchor,
                previous=known.get(name),
                retain=keep if retain else None,
            )

        def verify(names: tuple[str, ...]) -> dict[str, Revision]:
            verified_files: dict[str, Revision] = {}
            for name in names:
                verified, revision = verify_file(name)
                if not verified:
                    raise ApplicationError(f"Release file verification failed: {name}")
                if revision is not None:
                    verified_files[name] = revision
            return verified_files

        # A future and a wakeup for every file cost more than the kernel checks
        # for small, cached package files. Use a few contiguous verification ranges.
        batch_size = max(
            64, (len(files) + _NTFS_VERIFICATION_WORKERS - 1) // _NTFS_VERIFICATION_WORKERS
        )
        revisions: dict[str, Revision] = {}
        for checked in concurrently(verify, batched(files, batch_size, strict=False)):
            revisions.update(checked)
        return revisions


def _payload_paths(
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


def stage_package(
    install: Installation,
    archive: Path,
    *,
    local: bool = False,
    release_version: str | None = None,
    progress: Callable[[str, str | None], None] | None = None,
    staging_name: str | None = None,
    verification: ActivationVerification | None = None,
) -> str:
    """Install the package *archive* as a version and return its version id.

    A directory instead names a version this installation already holds, the
    prepared update ``update activate`` selects: it is verified in place.
    """
    if release_version is not None:
        release_version = normalize_release_version(release_version)
    archive = archive.expanduser().resolve()
    if archive.is_dir():
        return _verify_installed_version(
            install, archive, release_version=release_version, verification=verification
        )
    _require_archive(archive, public_key=None if local else install.release_public_key)
    identity = (
        None if local else _downloaded_identity(archive, required=release_version is not None)
    )
    full_name = package_name(install.install_shape)
    app_name = part_name(full_name, "app")
    split = archive.name == app_name if local else _split_offered(identity)
    if split and archive.name != app_name:
        raise ApplicationError("The package does not match the advertised split release format")
    staging_path = "staging" if staging_name is None else f"staging/{safe_id(staging_name)}"
    staging = contained(install.root, staging_path)
    staging.mkdir(parents=True, exist_ok=True)
    import tempfile

    temporary = Path(tempfile.mkdtemp(prefix=RELEASE_STAGING_PREFIX, dir=staging))
    try:
        with zipfile.ZipFile(archive) as bundle:
            members, size = zip_members(bundle)
            member = members.pop("release.json", None)
            if member is None:
                raise ApplicationError("Release manifest is missing from the package")
            manifest_bytes = unpack_manifest(bundle, member, temporary / "release.json")
            manifest = _manifest(manifest_bytes)
            files = _release_files(
                manifest,
                shape=install.install_shape,
                platform=current_platform(),
                access=install.access,
            )
            expected = set(files) | {"release.json"}
            executables = _runtime_executables(manifest, files)
            if release_version is not None:
                _require_selected_release(manifest, release_version)
            selected_channel = "release" if release_version is not None else install.channel
            if not local and manifest.get("channel") != selected_channel:
                raise ApplicationError(
                    "Release package does not match the selected "
                    f"update channel '{selected_channel}'."
                )
            if identity is not None:
                _require_matching_identity(manifest, identity)
                if verification is not None and selected_channel == "release":
                    assets = identity.get("assets") or {}
                    if not isinstance(assets, dict):
                        raise ApplicationError("Invalid release asset inventory")
                    verification.notes_expected = bool(assets.get(changelog.ASSET))
            runtime = None
            if split:
                if not _split_offered(manifest):
                    raise ApplicationError(
                        "Release manifest does not declare split package support"
                    )
                runtime = {name: value for name, value in files.items() if is_runtime_member(name)}
                files = {name: value for name, value in files.items() if name not in runtime}
                if not runtime or len(runtime) + len(bundle.infolist()) > MAX_FILES:
                    raise ApplicationError("Split release runtime inventory is missing or invalid")
            require_inventory(set(files), set(members))
            if runtime is not None:
                _stage_runtime(
                    install,
                    archive,
                    temporary,
                    runtime,
                    manifest=manifest,
                    local=local,
                    release_version=release_version,
                    progress=progress,
                    executables=executables,
                    max_bytes=MAX_PAYLOAD_BYTES - size,
                    max_entries=MAX_FILES - len(bundle.infolist()),
                )
                if progress:
                    progress("Unpacking and verifying the app package", version_label(manifest))
            unpack_files(bundle, members, temporary, files)
        # File names on disk must also match (including on filesystems with
        # filename aliases). The bytes were already verified during each write.
        _payload_paths(temporary, expected, executables=executables)
        version_id = manifest["version_id"]
        destination = install.version(version_id)
        if verification is not None and (not local or verification.manifest_sha256 is not None):
            manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
            verification.require_manifest(manifest_sha256)
            verification.manifest_sha256 = manifest_sha256
        if exists_strict(destination, follow_symlinks=False):
            old = validate_release(
                destination,
                shape=install.install_shape,
                remove_bytecode_caches=True,
                verification=verification,
            )
            if old != manifest:
                raise ApplicationError("A different payload already uses this release identity")
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            temporary.rename(destination)
            if verification is not None:
                verification.manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
                verification.verify(destination, shape=install.install_shape, freshly_staged=True)
        return str(version_id)
    except (zipfile.BadZipFile, NotImplementedError, OSError) as exc:
        raise ApplicationError("Could not stage application package") from exc
    finally:
        try:
            if exists_strict(temporary, follow_symlinks=False):
                # Recheck the private tree before recursively removing it.
                shutil.rmtree(contained(install.root, f"{staging_path}/{temporary.name}"))
        except (ApplicationError, OSError) as exc:
            _LOGGER.warning("Release staging cleanup failed (path=%s error=%s)", temporary, exc)


def _split_offered(release: dict[str, Any] | None) -> bool:
    protocol = None if release is None else release.get("split_package_protocol")
    return type(protocol) is int and protocol == SPLIT_PACKAGE_PROTOCOL


def _require_archive(archive: Path, *, public_key: str | None) -> None:
    status = archive.lstat()
    if is_link_status(status) or not stat.S_ISREG(status.st_mode):
        raise ApplicationError("Release archive is not a regular file")
    if status.st_size > MAX_ARCHIVE_BYTES:
        raise ApplicationError("Release archive exceeds the size limit")
    if public_key is not None:
        signature_path = contained(archive.parent, archive.name + ".sig")
        if not signature_path.is_file() or signature_path.stat().st_size > 1024:
            raise ApplicationError("Release signature is missing or invalid")
        verify_signature(archive, signature_path.read_bytes(), public_key)


def _downloaded_identity(archive: Path, *, required: bool) -> dict[str, Any] | None:
    try:
        return read_json(
            contained(archive.parent, RELEASE_IDENTITY_ASSET), limit=MAX_IDENTITY_BYTES
        )
    except ApplicationError as exc:
        if required or not isinstance(exc.__cause__, FileNotFoundError):
            raise
        return None


def _reuse_runtime(
    install: Installation,
    target: Path,
    files: dict[str, str],
    max_bytes: int,
    executables: set[str],
) -> bool:
    try:
        source = install.version()
        manifest_path = contained(source, "release.json")
        if not manifest_path.is_file():
            return False
        active = read_json(manifest_path, limit=MAX_MANIFEST_BYTES)
        inventory = active.get("files")
        if not isinstance(inventory, dict) or files != {
            name: value for name, value in inventory.items() if is_runtime_member(name)
        }:
            return False
        copy_runtime(source, target, files, max_bytes, executables)
    except PackageWriteError:
        raise
    except (ApplicationError, OSError) as exc:
        _LOGGER.info("Cannot reuse the installed runtime: %s", exc)
        runtime = target / "runtime"
        if exists_strict(runtime, follow_symlinks=False):
            shutil.rmtree(runtime)
        return False
    return True


def _stage_runtime(
    install: Installation,
    app_archive: Path,
    target: Path,
    files: dict[str, str],
    *,
    manifest: dict[str, Any],
    local: bool,
    release_version: str | None,
    progress: Callable[[str, str | None], None] | None,
    executables: set[str] | None,
    max_bytes: int,
    max_entries: int,
) -> None:
    label = version_label(manifest)
    if progress:
        progress("Preparing the Python runtime", label)
    if _reuse_runtime(install, target, files, max_bytes, executables or set()):
        return
    name = part_name(package_name(install.install_shape), "runtime")
    archive = contained(app_archive.parent, name)

    def unpack_runtime(public_key: str | None) -> None:
        _require_archive(archive, public_key=public_key)
        with zipfile.ZipFile(archive) as bundle:
            members, _size = zip_members(bundle, max_bytes=max_bytes, max_entries=max_entries)
            require_inventory(set(files), set(members))
            if executables is not None and executables != {
                name for name, member in members.items() if (member.external_attr >> 16) & 0o111
            }:
                raise ApplicationError("Release runtime archive executable modes do not match")
            unpack_files(bundle, members, target, files)

    public_key = None if local else install.release_public_key
    if not local:
        # A retained archive can be signed by us and still belong to an older offer.
        # Validate its full contents against the target before accepting it.
        try:
            unpack_runtime(public_key)
            return
        except PackageWriteError:
            raise
        except ApplicationError, FileNotFoundError, zipfile.BadZipFile, NotImplementedError:
            runtime = target / "runtime"
            if exists_strict(runtime, follow_symlinks=False):
                shutil.rmtree(runtime)

        if progress:
            progress("Downloading the Python runtime", label)
        base = (
            f"{RELEASE_TAG_DOWNLOADS}/v{release_version}"
            if release_version is not None
            else install.asset_base(manifest.get("version"))
        )
        import httpx

        with httpx.Client(
            timeout=60, follow_redirects=True, trust_env=False, verify=ssl_context_for(base)
        ) as client:
            _download_archive(client, base, archive)
    elif not archive.is_file():
        raise ApplicationError(f"The selected app package needs its runtime package ({name})")
    if progress:
        progress("Unpacking and verifying the Python runtime", label)
    unpack_runtime(public_key)


def _verify_installed_version(
    install: Installation,
    version: Path,
    *,
    release_version: str | None = None,
    verification: ActivationVerification | None = None,
) -> str:
    """Verify an installed version exactly as staging its package would."""

    if version.parent != contained(install.root, "versions").resolve():
        raise ApplicationError("The selected application package is not an installed version")
    manifest = validate_release(
        version,
        shape=install.install_shape,
        platform=current_platform(),
        access=install.access,
        remove_bytecode_caches=True,
        verification=verification,
    )
    if release_version is not None:
        _require_selected_release(manifest, release_version)
    version_id = str(manifest["version_id"])
    if install.version(version_id).resolve() != version:
        raise ApplicationError("The installed version does not match its release identity")
    return version_id


def download_release(
    install: Installation,
    operation_id: str,
    *,
    progress: Callable[[str, str | None], None] | None = None,
    release_version: str | None = None,
    reviewed_version_id: str | None = None,
) -> Path | None:
    """Download the channel's package, or an explicitly selected published release.

    Reads the channel's release identity, then the package and its signature
    from the release it names, all from release downloads; it never queries the
    GitHub API, whose anonymous request limit shared IP addresses exhaust.
    Returns ``None`` without downloading when the channel publishes the version
    that is already active, and raises ``OlderReleaseError`` without downloading
    when it publishes one that is not newer (``_not_newer``).
    An explicit version uses its release tag independently of the update channel
    and can go back, but only to a release with version-switch support.
    """
    if release_version is not None:
        release_version = normalize_release_version(release_version)
    if not install.release_public_key:
        raise ApplicationError("Official updates require a configured release signing key")
    # Imported here: the CLI parser loads this module through `install`, and help
    # must not load httpx.
    import httpx

    directory = contained(install.root, f"downloads/{safe_id(operation_id)}")
    expected = package_name(install.install_shape)
    with httpx.Client(
        timeout=60,
        follow_redirects=True,
        trust_env=False,
        verify=ssl_context_for(install.download_base),
    ) as client:
        if release_version is not None:
            base, identity = selected_published_release(client, release_version)
        else:
            identity = _channel_identity(client, install.download_base, install.channel)
        label = version_label(identity)
        if identity["version_id"] == install.version().name:
            if release_version is not None:
                active = read_json(install.version() / "release.json", limit=32 * 1024**2)
                _require_selected_release(active, release_version)
                _require_matching_identity(active, identity)
            if progress:
                progress("The published version is already installed", label)
            return None
        active = read_json(install.version() / "release.json", limit=32 * 1024**2)
        if release_version is None and _not_newer(identity, active):
            raise OlderReleaseError(_older_release_message(install, identity, active))
        if reviewed_version_id and identity["version_id"] != reviewed_version_id:
            raise ReleaseOfferChangedError(
                "The offered release changed. Review the new notices and run the update again."
            )
        if release_version is None:
            base = install.asset_base(identity.get("version"))
        if _split_offered(identity):
            expected = part_name(expected, "app")
        if progress:
            progress("Downloading the application package", label)
        directory.mkdir(parents=True, exist_ok=True)
        # Keep the bounded wire document compact: pretty-printing an accepted
        # identity could exceed the same limit when staging reads it back.
        atomic_write_text(
            directory / RELEASE_IDENTITY_ASSET,
            json.dumps(identity, ensure_ascii=False, separators=(",", ":")),
        )
        archive = contained(directory, expected)
        _download_archive(client, base, archive)
    return archive


def _download_archive(client: httpx.Client, base: str, archive: Path) -> None:
    signature = contained(archive.parent, archive.name + ".sig")
    _download(client, f"{base}/{archive.name}", archive, MAX_ARCHIVE_BYTES)
    _download(client, f"{base}/{signature.name}", signature, 1024)


def selected_published_release(client: httpx.Client, version: str) -> tuple[str, dict[str, Any]]:
    """Read an exact release's identity and return it with the version-pinned asset base."""
    version = normalize_release_version(version)
    base = f"{RELEASE_TAG_DOWNLOADS}/v{version}"
    identity = _channel_identity(client, base, "release")
    _require_selected_release(identity, version)
    return base, identity


def newer_published_release(install: Installation, client: httpx.Client) -> dict[str, Any] | None:
    """The release identity the channel publishes when an update would install it.

    ``None`` when the channel publishes the active version or one that is not
    newer, exactly the cases in which ``download_release`` downloads nothing.
    Reads only the identity (at most ``MAX_IDENTITY_BYTES``).
    """
    identity = _channel_identity(client, install.download_base, install.channel)
    if identity["version_id"] == install.version().name:
        return None
    active = read_json(install.version() / "release.json", limit=32 * 1024**2)
    return None if _not_newer(identity, active) else identity


def _channel_identity(client: httpx.Client, base: str, channel: str) -> dict[str, Any]:
    identity = _release_identity(client, f"{base}/{RELEASE_IDENTITY_ASSET}")
    if identity.get("channel") != channel:
        raise ApplicationError(
            f"Release identity does not match the selected update channel '{channel}'."
        )
    return identity


def _release_numbers(manifest: dict[str, Any]) -> tuple[int, ...] | None:
    version = manifest.get("version")
    match = _RELEASE_NUMBERS.match(version) if isinstance(version, str) else None
    if match is None:
        return None
    numbers = [int(part) for part in match.group().split(".")]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    return tuple(numbers)


def _not_newer(offered: dict[str, Any], active: dict[str, Any]) -> bool:
    """Whether the channel's *offered* build would take the *active* one back.

    Versions order by their numeric release part. A version's main builds start
    with the commit that bumps the version for its release, so a release build
    of the version a main build carries is the earlier build (the very same
    build has the same version id and never gets here). Builds of one version
    order by their recorded commit time. Versions that do not parse are not
    ordered.
    """
    offered_numbers = _release_numbers(offered)
    active_numbers = _release_numbers(active)
    if offered_numbers is None or active_numbers is None:
        return False
    if offered_numbers != active_numbers:
        return offered_numbers < active_numbers
    if offered.get("channel") == "release" and active.get("channel") == "main":
        return True
    # Builds of one version, such as main builds or a local build of unpushed
    # commits, order by commit time. A build without it predates that record,
    # so it is not newer than an active build carrying it.
    active_time = _commit_time(active)
    if active_time is None:
        return False
    if "committed_at" not in offered:
        return True
    offered_time = _commit_time(offered)
    return offered_time is not None and offered_time <= active_time


def _commit_time(manifest: dict[str, Any]) -> datetime | None:
    value = manifest.get("committed_at")
    try:
        return parse_timestamp(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _older_release_message(
    install: Installation, offered: dict[str, Any], active: dict[str, Any]
) -> str:
    active_channel = active.get("channel")
    back = (
        f"Switch back with vbot application channel {active_channel} to keep receiving updates. "
        if active_channel in CHANNEL_DOWNLOADS and active_channel != install.channel
        else "Wait for a newer version. "
    )
    version = offered.get("version")
    deliberate = (
        f"To select this release explicitly, run vbot update {version}."
        if install.channel == "release"
        and isinstance(version, str)
        and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
        else "To select a published release explicitly, see vbot update --help."
    )
    return (
        f"The {install.channel} channel offers vBot {version_label(offered)}, which is not newer "
        f"than the active vBot {version_label(active)}. An update without an explicit version "
        f"does not go back to an older version. {back}{deliberate}"
    )


def _release_identity(client: httpx.Client, url: str) -> dict[str, Any]:
    """Read the version identity every release publishes beside its packages."""
    content = bytearray()
    with client.stream("GET", url) as response:
        if response.status_code == 404:
            raise ApplicationError(
                f"The channel's release publishes no {RELEASE_IDENTITY_ASSET} version identity, "
                "so vbot update cannot install it"
            )
        response.raise_for_status()
        if response.url.scheme != "https":
            raise ApplicationError("Release download redirected to an insecure URL")
        for chunk in response.iter_bytes(chunk_size=MAX_IDENTITY_BYTES + 1):
            if len(content) + len(chunk) > MAX_IDENTITY_BYTES:
                raise ApplicationError("Release identity exceeds the size limit")
            content.extend(chunk)
    try:
        value = json.loads(content)
    except ValueError as exc:
        raise ApplicationError("Release identity is not valid JSON") from exc
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise ApplicationError("Unsupported release identity")
    safe_id(value.get("version_id"))
    return value


def _resumed_size(
    response: httpx.Response, offset: int, previous_size: int | None, etag: str | None
) -> int | None:
    """Validate the suffix before appending to the existing representation."""
    match = re.fullmatch(
        r"bytes ([0-9]{1,19})-([0-9]{1,19})/([0-9]{1,19})",
        response.headers.get("Content-Range", ""),
    )
    if response.status_code != 206 or not match:
        return None
    start, end, total = map(int, match.groups())
    if (
        start == offset
        and start <= end == total - 1
        and previous_size in (None, total)
        and response.headers.get("Content-Length", str(total - start)) == str(total - start)
        and response.headers.get("ETag", etag) == etag
        and response.headers.get("Content-Encoding", "identity").lower() == "identity"
    ):
        return total
    return None


def _download(client: httpx.Client, url: str, target: Path, limit: int) -> None:
    """Resume a broken transfer within this operation when its bytes are identifiable."""
    import httpx

    count = 0
    total: int | None = None
    etag: str | None = None
    for attempt in range(3):
        headers = {"Accept-Encoding": "identity"}
        resume = count > 0 and etag is not None
        if resume and etag is not None:
            headers.update({"Range": f"bytes={count}-", "If-Range": etag})
        try:
            with client.stream("GET", url, headers=headers) as stream:
                if stream.url.scheme != "https":
                    raise ApplicationError("Release download redirected to an insecure URL")
                if stream.status_code == 404:
                    raise ApplicationError(
                        f"No matching signed application package in this release ({target.name})"
                    )
                identity = stream.headers.get("Content-Encoding", "identity").lower() == "identity"
                length = stream.headers.get("Content-Length", "")
                size = int(length) if identity and re.fullmatch(r"[0-9]{1,19}", length) else None
                if resume and stream.status_code in (206, 416):
                    total = _resumed_size(stream, count, total, etag)
                    if total is None:
                        if attempt == 2:
                            raise ApplicationError(
                                "Release download returned an invalid byte range"
                            )
                        count, etag, total = 0, None, None
                        continue
                else:
                    stream.raise_for_status()
                    if stream.status_code != 200:
                        raise ApplicationError("Release download returned an incomplete response")
                    count, total = 0, size
                    tag = stream.headers.get("ETag", "")
                    etag = tag if identity and re.fullmatch(r'"[!#-~\x80-\xff]*"', tag) else None
                if total is not None and total > limit:
                    raise ApplicationError("Release download exceeds the size limit")
                with target.open("ab" if count else "wb") as output:
                    for chunk in stream.iter_bytes():
                        if count + len(chunk) > limit:
                            raise ApplicationError("Release download exceeds the size limit")
                        if total is not None and count + len(chunk) > total:
                            raise ApplicationError("Release download exceeds its declared size")
                        output.write(chunk)
                        count += len(chunk)
                    if total is not None and count != total:
                        raise httpx.RemoteProtocolError(
                            "Release download ended before its declared size"
                        )
                    output.flush()
                    os.fsync(output.fileno())
                    return
        except (
            httpx.ReadError,
            httpx.ReadTimeout,
            httpx.RemoteProtocolError,
            httpx.ConnectError,
            httpx.ConnectTimeout,
        ):
            if attempt == 2:
                raise
