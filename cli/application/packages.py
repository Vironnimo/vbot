"""Authenticated, bounded release extraction into immutable version directories."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import zipfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cli.application import _release_validation
from cli.application._package_payload import (
    MAX_FILES,
    MAX_MANIFEST_BYTES,
    MAX_PAYLOAD_BYTES,
    PackageWriteError,
    copy_runtime,
    require_inventory,
    unpack_files,
    unpack_manifest,
    zip_members,
)
from cli.application._release_download import MAX_ARCHIVE_BYTES, release_client
from cli.application._release_download import download_archive as _download_archive
from cli.application._release_validation import (
    SERVER_ACCESS_PROTOCOL as SERVER_ACCESS_PROTOCOL,
)
from cli.application._release_validation import (
    VERSION_SWITCH_PROTOCOL as VERSION_SWITCH_PROTOCOL,
)
from cli.application._release_validation import (
    ActivationVerification,
    read_bound_manifest,
    require_version_switch_release,
    validate_release,
    verify_signature,
)
from cli.application._release_validation import (
    digest as digest,
)
from cli.application._release_validation import (
    digest_files as digest_files,
)
from cli.application._release_validation import (
    require_access_compatible_release as require_access_compatible_release,
)
from cli.application.package_parts import is_runtime_member, part_name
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
from core.utils import changelog
from core.utils.atomic import atomic_write_text
from core.utils.file_status import exists_strict, is_link_status
from core.utils.timestamps import parse_timestamp

if TYPE_CHECKING:
    import httpx

RELEASE_STAGING_PREFIX = "release-"
#: Published beside the packages of a release; names the version they contain so an
#: update can skip a download when that version is already active.
RELEASE_IDENTITY_ASSET = "vbot-release.json"
#: Every installed updater refuses a larger identity; ``scripts/release_assets.py``
#: keeps the published one, asset digests included, within it.
MAX_IDENTITY_BYTES = 4096
_LOGGER = logging.getLogger("vbot.application.packages")
# The numeric release part of a version (`0.4.25` of `0.4.25` or `1.1.0.dev3`).
_RELEASE_NUMBERS = re.compile(r"[0-9]+(?:\.[0-9]+)*")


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
    split = archive.name == app_name if local else _release_validation.split_offered(identity)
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
            manifest = _release_validation.manifest(manifest_bytes)
            files = _release_validation.release_files(
                manifest,
                shape=install.install_shape,
                platform=current_platform(),
                access=install.access,
            )
            expected = set(files) | {"release.json"}
            executables = _release_validation.runtime_executables(manifest, files)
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
                if not _release_validation.split_offered(manifest):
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
        _release_validation.payload_paths(temporary, expected, executables=executables)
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
                manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
                verification.manifest_sha256 = manifest_sha256
                if verification.protected_files is not None and os.name == "nt":
                    verification.verify(destination, shape=install.install_shape)
                else:
                    verification.release = read_bound_manifest(destination, manifest_sha256)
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
        with release_client(base) as client:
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
    directory = contained(install.root, f"downloads/{safe_id(operation_id)}")
    expected = package_name(install.install_shape)
    with release_client(install.download_base) as client:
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
        if _release_validation.split_offered(identity):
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
