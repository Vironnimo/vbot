"""Release packaging shared by the Windows and Linux package builders.

A package is one version directory (``app/`` sources, ``runtime/`` private
CPython with dependencies, ``release.json`` inventory) zipped with paths
relative to that directory, optionally signed, plus the ``vbot-release.json``
identity that tells updaters which version and package formats a release publishes.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import zipfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli.application.package_parts import SPLIT_PACKAGE_PROTOCOL, is_runtime_member, part_name
from cli.application.payload import PayloadError
from cli.application.state import package_name
from core.utils.processes import subprocess_creation_flags
from core.utils.timestamps import format_canonical_timestamp, parse_timestamp

BuildError = PayloadError

#: The one CPython minor version vBot supports. Every package bundles it, the
#: runtime dependency locks resolve for it, and ``pyproject.toml``, the CI
#: workflows and ``scripts/linux/python.lock.json`` name it as well
#: (``tests/scripts/test_package_build.py``).
PYTHON_VERSION = "3.14"
CHANNELS = ("release", "main")
INVENTORY_NAME = "vbot-runtime-inventory.json"
RELEASE_IDENTITY_NAME = "vbot-release.json"
_ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
#: Tracked sources whose state a signed package must match exactly.
RELEASE_SOURCE_PATHS = (
    "changelog",
    "core",
    "server",
    "cli",
    "desktop",
    "resources",
    "pyproject.toml",
    "LICENSE",
    "THIRD_PARTY_NOTICES.md",
    "scripts/package_build.py",
    "scripts/build_windows.py",
    "scripts/build_linux.py",
    "scripts/windows",
    "scripts/linux",
)


def version_id(version: str, revision: str) -> str:
    clean_version = re.sub(r"[^a-z0-9]+", "_", version.lower()).strip("_")
    clean_revision = re.sub(r"[^a-z0-9]", "", revision.lower())[:12]
    value = f"v{clean_version}_{clean_revision}"
    if not clean_version or not clean_revision or len(value) > 128:
        raise BuildError("version and revision must form a safe application version id")
    return value


def dependency_inventory(site: Path) -> list[dict[str, str]]:
    packages: list[dict[str, str]] = []
    if not site.is_dir():
        return packages
    for metadata in sorted(site.glob("*.dist-info"), key=lambda item: item.name.casefold()):
        name = version = None
        metadata_file = metadata / "METADATA"
        if metadata_file.is_file():
            for line in metadata_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("Name: "):
                    name = line[6:].strip()
                elif line.startswith("Version: "):
                    version = line[9:].strip()
                if name and version:
                    break
        if name and version:
            packages.append({"name": name, "version": version})
    return packages


def write_inventory(runtime: Path, site: Path) -> None:
    (runtime / INVENTORY_NAME).write_text(
        json.dumps({"schema_version": 1, "packages": dependency_inventory(site)}, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def verify_release_source(source: Path, revision: str) -> None:
    """Bind a signed artifact to the exact clean tracked source revision."""
    head = _git(source, "rev-parse", "HEAD")
    if head.returncode or revision.lower() != head.stdout.strip().lower():
        raise BuildError("release revision must equal the checkout HEAD")
    status = _git(
        source, "status", "--porcelain", "--untracked-files=all", "--", *RELEASE_SOURCE_PATHS
    )
    if status.returncode or status.stdout.strip():
        raise BuildError("release mode requires clean tracked application sources")


def commit_time(source: Path, revision: str) -> str | None:
    """The revision's committer time as canonical UTC, or None without its Git history.

    Main builds share their release version; updates order them by this time.
    """
    result = _git(source, "show", "-s", "--format=%cI", revision)
    if result.returncode:
        return None
    try:
        return format_canonical_timestamp(parse_timestamp(result.stdout.strip()))
    except ValueError:
        return None


def write_build_history(source: Path, app: Path, revision: str) -> None:
    """Include the recent commit graph, without authors, message bodies or a Git checkout."""
    if not re.fullmatch(r"[a-fA-F0-9]{40}", revision):
        return
    if not (source / ".git").exists():
        return
    log = _git(source, "log", "--topo-order", "-1024", "--format=%H%x00%P%x00%s", revision, "--")
    if log.returncode:
        return
    commits = {}
    for line in log.stdout.split("\n"):
        if not line:
            continue
        sha, parents, subject = line.split("\0", 2)
        commits[sha] = [parents.split(), subject if len(subject) <= 256 else subject[:253] + "..."]
    if revision.lower() in commits:
        (app / "build-history.json").write_text(
            json.dumps(commits, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
            newline="\n",
        )


def _git(source: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=source,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=subprocess_creation_flags(),
    )


#: Concurrent readers for payload hashing, as the updater's ``_package_payload.FILE_WORKERS``.
HASH_WORKERS = 16


def remove_bytecode_caches(root: Path) -> None:
    """Drop inherited caches before producing the package's own bytecode."""
    for directory in root.rglob("__pycache__"):
        if directory.is_dir():
            shutil.rmtree(directory)
    for suffix in ("*.pyc", "*.pyo"):
        for path in root.rglob(suffix):
            path.unlink()


_COMPILE_BYTECODE = """
import pathlib, py_compile, sys

root = pathlib.Path(sys.argv[1])
if sys.implementation.name != "cpython" or ".".join(map(str, sys.version_info[:2])) != sys.argv[2]:
    raise SystemExit("bytecode compilation requires the package's supported CPython runtime")
from compression import zstd

if zstd.decompress(zstd.compress(b"vbot")) != b"vbot":
    raise SystemExit("the packaged runtime cannot round-trip Zstandard Session payloads")
# Resources can contain scripts for a different Python, notably Skills. Only
# bundled Extensions are imported into the server's interpreter.
app_roots = ("core", "cli", "server", "desktop", "resources/extensions")
roots = [root / "app" / name for name in app_roots]
roots += [root / "runtime" / "Lib", root / "runtime" / "lib" / ("python" + sys.argv[2])]
for base in roots:
    if not base.is_dir():
        continue
    for path in sorted(base.rglob("*.py")):
        if {"test", "tests", "__pycache__"}.intersection(path.relative_to(base).parts[:-1]):
            continue
        # The signed release inventory verifies both sources and caches. Hash
        # caches survive extraction/relocation; unchecked mode avoids rereading
        # every source at startup. Never inherit unchecked caches from inputs.
        py_compile.compile(
            str(path), dfile=path.relative_to(root).as_posix(), doraise=True,
            optimize=0, invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
        )
"""


def compile_bytecode(version_root: Path, interpreter: Path) -> None:
    """Build deterministic caches with the exact runtime that will load them.

    Call before the release inventory is written. ``-B`` suppresses incidental
    import caches, not these explicit compilations; runtime hosts keep ``-B``.
    """
    remove_bytecode_caches(version_root)
    result = subprocess.run(
        [
            str(interpreter),
            "-I",
            "-S",
            "-B",
            "-c",
            _COMPILE_BYTECODE,
            str(version_root.resolve()),
            PYTHON_VERSION,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess_creation_flags(),
    )
    if result.returncode:
        raise BuildError(f"packaged bytecode compilation failed:\n{result.stdout}\n{result.stderr}")


def file_hashes(version_root: Path) -> dict[str, str]:
    paths: dict[str, Path] = {}
    seen: set[str] = set()
    for base in (version_root / "app", version_root / "runtime"):
        for path in sorted(base.rglob("*"), key=lambda item: item.as_posix().casefold()):
            if path.is_symlink():
                raise BuildError(f"payload contains a link: {path.relative_to(version_root)}")
            if not path.is_file():
                continue
            relative = path.relative_to(version_root).as_posix()
            folded = relative.casefold()
            if folded in seen:
                raise BuildError(f"case-colliding payload path: {relative}")
            seen.add(folded)
            paths[relative] = path
    # Windows scans every newly written file on its first open; sequential hashing
    # of a fresh payload waits for those scans one by one.
    with ThreadPoolExecutor(max_workers=HASH_WORKERS) as pool:
        return dict(zip(paths, pool.map(_digest, paths.values()), strict=True))


def _digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def write_manifest(
    version_root: Path,
    *,
    version: str,
    revision: str,
    platform: str,
    shape: str,
    channel: str,
    committed_at: str | None = None,
) -> dict[str, Any]:
    if channel not in CHANNELS:
        raise BuildError(f"unknown update channel: {channel}")
    files = file_hashes(version_root)
    manifest = {
        "schema_version": 1,
        "bootstrap_protocol": 1,
        "version_id": version_root.name,
        "version": version,
        "revision": revision,
        "platform": platform,
        "install_shape": shape,
        "channel": channel,
        "files": files,
    }
    if committed_at is not None:
        manifest["committed_at"] = format_canonical_timestamp(parse_timestamp(committed_at))
    # --source can name an older checkout than the running builder. Only the
    # staged source's declarations prove which deployment contracts it supports.
    with (version_root / "app" / "pyproject.toml").open("rb") as stream:
        project = tomllib.load(stream)
    declarations = project.get("tool", {}).get("vbot", {}).get("package", {})
    for source_name, manifest_name in (
        ("server-access-protocol", "server_access_protocol"),
        ("version-switch-protocol", "version_switch_protocol"),
        ("first-install-recovery-protocol", "first_install_recovery_protocol"),
        ("split-package-protocol", "split_package_protocol"),
        ("deferred-update-checkpoint-protocol", "deferred_update_checkpoint_protocol"),
    ):
        if source_name == "server-access-protocol" and shape == "desktop-client":
            continue
        protocol = declarations.get(source_name)
        if protocol is not None:
            if type(protocol) is not int or protocol < 1:
                raise BuildError(f"{source_name} must be a positive integer")
            manifest[manifest_name] = protocol
    if (
        platform.startswith("linux-")
        and manifest.get("split_package_protocol") == SPLIT_PACKAGE_PROTOCOL
    ):
        # A file hash alone does not bind Unix executable permissions.
        manifest["runtime_executables"] = [
            name
            for name in sorted(files)
            if is_runtime_member(name) and (version_root / name).stat().st_mode & 0o111
        ]
    (version_root / "release.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return manifest


def _write_member(
    bundle: zipfile.ZipFile, path: Path, name: str, *, level: int | None = None
) -> None:
    # Preserve executable bits, but never let the build machine's mtimes affect
    # the archive bytes or fail the build for files older than the ZIP epoch.
    member = zipfile.ZipInfo.from_file(path, name, strict_timestamps=False)
    member.date_time = _ZIP_TIMESTAMP
    if level is not None:
        member.compress_type = zipfile.ZIP_DEFLATED
        member.compress_level = level
    with path.open("rb") as source, bundle.open(member, "w") as target:
        shutil.copyfileobj(source, target, 1024 * 1024)


def write_archive(version_root: Path, archive: Path) -> None:
    """Zip a version with paths relative to it; Unix modes survive for executables."""
    archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "w") as bundle:
        for path in sorted(version_root.rglob("*"), key=lambda item: item.as_posix().casefold()):
            if path.is_file():
                _write_member(bundle, path, path.relative_to(version_root).as_posix(), level=9)


def _write_split_archives(
    version_root: Path,
    manifest: dict[str, Any],
    app: Path,
    runtime: Path,
    *,
    local: bool,
) -> None:
    with zipfile.ZipFile(app, "w") as app_bundle, zipfile.ZipFile(runtime, "w") as runtime_bundle:
        for name in sorted((*manifest["files"], "release.json"), key=str.casefold):
            bundle = runtime_bundle if is_runtime_member(name) else app_bundle
            level = None if bundle is runtime_bundle and local else 6
            _write_member(bundle, version_root / name, name, level=level)


def write_update_archives(
    version_root: Path,
    archive: Path,
    manifest: dict[str, Any],
    *,
    release_mode: bool,
    split_packages: bool,
    update_parts_only: bool = False,
) -> tuple[Path, ...]:
    supports_split = manifest.get("split_package_protocol") == SPLIT_PACKAGE_PROTOCOL
    if (split_packages or update_parts_only) and not supports_split:
        raise BuildError("the packaged source does not support this split package protocol")
    if update_parts_only and release_mode:
        raise BuildError("release builds require the full update archive")
    if not (split_packages or update_parts_only or (release_mode and supports_split)):
        write_archive(version_root, archive)
        return (archive,)

    app = archive.with_name(part_name(archive.name, "app"))
    runtime = archive.with_name(part_name(archive.name, "runtime"))
    archive.parent.mkdir(parents=True, exist_ok=True)
    if update_parts_only:
        _write_split_archives(version_root, manifest, app, runtime, local=True)
        return app, runtime

    # Both formats are published. Compress the full ZIP and the split ZIPs
    # concurrently while keeping per-archive member order deterministic.
    with ThreadPoolExecutor(max_workers=1) as pool:
        full = pool.submit(write_archive, version_root, archive)
        _write_split_archives(version_root, manifest, app, runtime, local=False)
        full.result()
    return archive, app, runtime


def write_smoke_update_archive(
    payload: Path, directory: Path, manifest: dict[str, Any], *, version_id: str
) -> Path:
    """Make a disposable successor for the package lifecycle smoke."""
    split = manifest.get("split_package_protocol") == SPLIT_PACKAGE_PROTOCOL
    name = "candidate.zip"
    if split:
        name = part_name(package_name(manifest["install_shape"], manifest["platform"]), "app")
    archive = directory / name
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as bundle:
        # A modern build must complete the update with the installed runtime.
        # Omitting its sibling archive makes an unintended fallback observable.
        for member in manifest["files"]:
            if not split or not is_runtime_member(member):
                _write_member(bundle, payload / member, member)
        bundle.writestr("release.json", json.dumps(dict(manifest, version_id=version_id)))
    return archive


def write_release_identity(
    artifacts: Path, manifest: dict[str, Any], *, split_packages: bool = False
) -> None:
    identity = {
        "schema_version": 1,
        **{name: manifest[name] for name in ("version_id", "version", "revision", "channel")},
    }
    for name in ("committed_at", "version_switch_protocol"):
        if name in manifest:
            identity[name] = manifest[name]
    if split_packages:
        identity["split_package_protocol"] = SPLIT_PACKAGE_PROTOCOL
    (artifacts / RELEASE_IDENTITY_NAME).write_text(
        json.dumps(identity, indent=2) + "\n", encoding="utf-8", newline="\n"
    )


def sign_archive(
    archive: Path,
    key_environment: str,
    *,
    fallback: Callable[[Path, Path, str], str] | None = None,
) -> str:
    """Write ``<archive>.sig`` over the raw SHA256 digest; return the public key."""
    encoded_key = os.environ.get(key_environment)
    if not encoded_key:
        raise BuildError(f"release signing requires the key environment {key_environment}")
    signature = archive.with_suffix(archive.suffix + ".sig")
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError:
        if fallback is None:
            raise BuildError("release signing requires the cryptography package") from None
        public_key = fallback(archive, signature, key_environment)
    else:
        try:
            key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(encoded_key, validate=True))
        except ValueError as exc:
            raise BuildError(
                "release signing key must be a base64 raw Ed25519 private key"
            ) from exc
        with archive.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").digest()
        signature.write_bytes(base64.b64encode(key.sign(digest)) + b"\n")
        public_key = base64.b64encode(
            key.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
        ).decode("ascii")
    if not public_key:
        raise BuildError("release signing key must be a base64 raw Ed25519 private key")
    return public_key
