"""Release packaging shared by the Windows and Linux package builders.

A package is one version directory (``app/`` sources, ``runtime/`` private
CPython with dependencies, ``release.json`` inventory) zipped with paths
relative to that directory, optionally signed, plus the ``vbot-release.json``
identity that tells updaters which version a release publishes.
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

from cli.application.payload import PayloadError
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


#: Concurrent readers for payload hashing, as the updater's ``packages.FILE_WORKERS``.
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
    manifest = {
        "schema_version": 1,
        "bootstrap_protocol": 1,
        "version_id": version_root.name,
        "version": version,
        "revision": revision,
        "platform": platform,
        "install_shape": shape,
        "channel": channel,
        "files": file_hashes(version_root),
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
    ):
        if source_name == "server-access-protocol" and shape == "desktop-client":
            continue
        protocol = declarations.get(source_name)
        if protocol is not None:
            if type(protocol) is not int or protocol < 1:
                raise BuildError(f"{source_name} must be a positive integer")
            manifest[manifest_name] = protocol
    (version_root / "release.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def write_archive(version_root: Path, archive: Path) -> None:
    """Zip a version with paths relative to it; Unix modes survive for executables."""
    archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for path in sorted(version_root.rglob("*"), key=lambda item: item.as_posix().casefold()):
            if path.is_file():
                bundle.write(path, path.relative_to(version_root).as_posix())


def write_release_identity(artifacts: Path, manifest: dict[str, Any]) -> None:
    identity = {
        "schema_version": 1,
        **{name: manifest[name] for name in ("version_id", "version", "revision", "channel")},
    }
    for name in ("committed_at", "version_switch_protocol"):
        if name in manifest:
            identity[name] = manifest[name]
    (artifacts / RELEASE_IDENTITY_NAME).write_text(
        json.dumps(identity, indent=2) + "\n", encoding="utf-8"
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
        signature.write_text(
            base64.b64encode(key.sign(digest)).decode("ascii") + "\n", encoding="ascii"
        )
        public_key = base64.b64encode(
            key.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
        ).decode("ascii")
    if not public_key:
        raise BuildError("release signing key must be a base64 raw Ed25519 private key")
    return public_key
