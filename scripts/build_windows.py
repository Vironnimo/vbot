"""Build a versioned, source-readable Windows application payload."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli.application.payload import APP_FILES, SHAPES, app_paths, copy_application
from cli.application.runtime_sqlite import RuntimeSQLiteError, provision_runtime_sqlite
from cli.application.state import ApplicationLockBusyError, exclusive, package_name
from core.utils.file_status import is_file_strict
from core.utils.processes import subprocess_creation_flags
from scripts.package_build import (
    CHANNELS,
    INVENTORY_NAME,
    PYTHON_VERSION,
    BuildError,
    commit_time,
    compile_bytecode,
    remove_bytecode_caches,
    sign_archive,
    verify_release_source,
    write_build_history,
    write_inventory,
    write_manifest,
    write_release_identity,
    write_update_archives,
)
from scripts.package_build import version_id as safe_version_id
from scripts.windows.native_hosts import compile_hosts, run_tool

__all__ = ["APP_FILES", "BuildError", "app_paths", "copy_application"]

PLATFORM = "windows-x86_64"
#: The checkout this builder runs from; its runtime preparation code keys the runtime cache.
CODE_ROOT = Path(__file__).resolve().parent.parent
#: Everything besides the input runtime that decides a prepared runtime's content.
RUNTIME_KEY_FILES = (
    "scripts/windows/requirements-{shape}.lock",
    "scripts/windows/requirements-build.lock",
    "scripts/windows/sqlite.lock.json",
    "scripts/build_windows.py",
    "scripts/package_build.py",
    "cli/application/runtime_sqlite.py",
)
RUNTIME_DLL = f"python{PYTHON_VERSION.replace('.', '')}.dll"


def _copy_tree(
    source: Path, destination: Path, *, excluded_root_entries: frozenset[str] = frozenset()
) -> None:
    if source.is_symlink() or source.is_junction():
        raise BuildError(f"runtime payload contains a link: {source}")
    destination.mkdir(parents=True, exist_ok=True)
    for child in sorted(source.iterdir(), key=lambda item: item.name.casefold()):
        if child.name in excluded_root_entries:
            continue
        if child.is_symlink() or child.is_junction():
            raise BuildError(f"runtime payload contains a link: {child}")
        target = destination / child.name
        if child.is_dir():
            _copy_tree(child, target)
        elif child.is_file():
            shutil.copy2(child, target)


def _site_packages(runtime: Path) -> Path:
    return runtime / "Lib" / "site-packages"


def _has_proxy_tools(runtime: Path) -> bool:
    # The source-only requirement can yield a wheel containing just metadata.
    return is_file_strict(_site_packages(runtime) / "proxy_tools" / "__init__.py")


@contextmanager
def _dependency_interpreter(source: Path, app_source: Path, shape: str) -> Iterator[Path]:
    """Keep the Desktop-only source build's backend pinned and outside the payload."""
    interpreter = _runtime_python(source)
    if shape == "server":
        yield interpreter
        return
    lock = app_source / "scripts/windows/requirements-build.lock"
    if not lock.is_file():
        raise BuildError(f"missing locked Windows build requirements: {lock}")
    with tempfile.TemporaryDirectory(prefix="vbot-build-dependencies-") as temporary:
        environment = Path(temporary)
        run_tool([str(interpreter), "-B", "-m", "venv", "--without-pip", str(environment)])
        build_python = environment / (
            "Scripts/python.exe" if sys.platform == "win32" else "bin/python"
        )
        run_tool(
            [
                sys.executable,
                "-B",
                "-m",
                "pip",
                "--python",
                str(build_python),
                "install",
                "--disable-pip-version-check",
                "--no-input",
                "--require-hashes",
                "--only-binary=:all:",
                "-r",
                str(lock),
            ]
        )
        yield build_python


def copy_runtime(source: Path, destination: Path, *, app_source: Path, shape: str) -> None:
    if not source.is_dir():
        raise BuildError("runtime must be a prepared CPython directory")
    root_aliases = (
        frozenset({"python3.exe", f"python{PYTHON_VERSION}.exe"})
        if (source / "python.exe").is_file()
        else frozenset()
    )
    _copy_tree(source, destination, excluded_root_entries=root_aliases)
    _runtime_python(destination)
    if not all(
        (destination / "Lib" / module / "__init__.py").is_file() for module in ("venv", "ensurepip")
    ):
        raise BuildError("runtime must include venv and ensurepip for managed environments")
    if not (destination / RUNTIME_DLL).is_file():
        raise BuildError(f"runtime must be CPython {PYTHON_VERSION} x64")
    try:
        provision_runtime_sqlite(destination, app_source)
    except (OSError, RuntimeSQLiteError) as error:
        raise BuildError(f"runtime SQLite provisioning failed: {error}") from error
    lock = app_source / "scripts" / "windows" / f"requirements-{shape}.lock"
    if not lock.is_file():
        raise BuildError(f"missing locked Windows runtime requirements: {lock}")
    site = _site_packages(destination)
    source_site = _site_packages(source)
    if source_site.is_dir() and any(
        item.name not in {"pip", "setuptools", "wheel"}
        and not item.name.startswith(("pip-", "setuptools-", "wheel-"))
        for item in source_site.iterdir()
    ):
        # Only the shape's lock provisions packages; the input runtime's never ship.
        shutil.rmtree(site, ignore_errors=True)
    site.mkdir(parents=True, exist_ok=True)
    with _dependency_interpreter(source, app_source, shape) as interpreter:
        run_tool(
            [
                sys.executable,
                "-B",
                "-m",
                "pip",
                "--python",
                str(interpreter),
                "install",
                "--disable-pip-version-check",
                "--no-input",
                "--target",
                str(site),
                # The builder compiles with final package-relative filenames.
                "--no-compile",
                "--require-hashes",
                "--only-binary=:all:",
                "--no-build-isolation",
                *(["--no-binary=proxy-tools", "--no-cache-dir"] if shape != "server" else []),
                "-r",
                str(lock),
            ]
        )
    if shape != "server" and not _has_proxy_tools(destination):
        raise BuildError("the locked proxy-tools source build did not install its Python module")
    # Only shared feature models ship in the dependency. The app supplies
    # Hey Nabu; all other phrase heads are installed from its pinned catalog.
    model_directory = site / "pyopen_wakeword" / "models"
    for model_path in model_directory.glob("*.tflite"):
        if model_path.name not in {"melspectrogram.tflite", "embedding_model.tflite"}:
            model_path.unlink()
    write_inventory(destination, site)


def _runtime_key(source: Path, *, app_source: Path, shape: str) -> str:
    digest = hashlib.sha256()
    try:
        pip_version = importlib.metadata.version("pip")
    except importlib.metadata.PackageNotFoundError:
        pip_version = ""
    digest.update(repr((shape, sys.version, pip_version)).encode())
    for template in RUNTIME_KEY_FILES:
        relative = template.format(shape=shape)
        root = app_source if relative.endswith((".lock", ".json")) else CODE_ROOT
        path = root / relative
        content = path.read_bytes() if path.is_file() else b"<missing>"
        digest.update(repr((relative, hashlib.sha256(content).hexdigest())).encode())
    # Bytecode comes and goes whenever the input interpreter runs; copy_runtime drops it.
    for path in sorted(source.rglob("*"), key=lambda item: item.as_posix()):
        if "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"} or not path.is_file():
            continue
        status = path.stat()
        relative = path.relative_to(source).as_posix()
        digest.update(repr((relative, status.st_size, status.st_mtime_ns)).encode())
    return digest.hexdigest()


def prepare_runtime(
    source: Path, destination: Path, *, app_source: Path, shape: str, cache: Path | None = None
) -> None:
    """Copy and provision the runtime; with *cache*, reuse one prepared from the same inputs.

    The cache keeps one prepared runtime per shape, keyed by the input runtime's files,
    the shape's dependency lock, the SQLite lock and the code that prepares it.
    """
    if cache is not None:
        try:
            with exclusive(cache, f"runtime-{shape}"):
                _prepare_cached_runtime(source, destination, app_source, shape, cache)
                return
        except ApplicationLockBusyError:
            # Another build is using this shape's cache. Provision this build's own copy.
            pass
    copy_runtime(source, destination, app_source=app_source, shape=shape)
    remove_bytecode_caches(destination)


def _prepare_cached_runtime(
    source: Path, destination: Path, app_source: Path, shape: str, cache: Path
) -> None:
    key = _runtime_key(source, app_source=app_source, shape=shape)
    entry = cache / shape
    cached_runtime = entry / "runtime"
    stamp = entry / "key"
    if (
        is_file_strict(stamp)
        and stamp.read_text(encoding="ascii") == key
        and (shape == "server" or _has_proxy_tools(cached_runtime))
    ):
        _copy_tree(cached_runtime, destination)
        return
    partial = cache / f"{shape}.partial"
    for stale in (partial, entry):
        if stale.exists():
            shutil.rmtree(stale)
    copy_runtime(source, partial / "runtime", app_source=app_source, shape=shape)
    remove_bytecode_caches(partial / "runtime")
    (partial / "key").write_text(key, encoding="ascii", newline="\n")
    partial.rename(entry)
    _copy_tree(cached_runtime, destination)


def _runtime_python(runtime: Path) -> Path:
    candidates = (runtime / "python.exe", runtime / "python3.exe")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise BuildError("runtime does not contain python.exe")


def _sign_with_packaged_runtime(
    executable: Path, archive: Path, signature: Path, key_environment: str
) -> str:
    script = (
        "import base64,hashlib,os,sys;"
        "from cryptography.hazmat.primitives import serialization;"
        "from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey;"
        "key=Ed25519PrivateKey.from_private_bytes(base64.b64decode(os.environ[sys.argv[3]],"
        "validate=True));digest=hashlib.file_digest(open(sys.argv[1],'rb'),'sha256').digest();"
        "open(sys.argv[2],'wb').write(base64.b64encode(key.sign(digest))+b'\\n');"
        "print(base64.b64encode(key.public_key().public_bytes(serialization.Encoding.Raw,"
        "serialization.PublicFormat.Raw)).decode())"
    )
    result = subprocess.run(
        [str(executable), "-c", script, str(archive), str(signature), key_environment],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        creationflags=subprocess_creation_flags(),
    )
    if result.returncode != 0:
        raise BuildError(f"packaged release signer failed: {result.stderr.strip()}")
    return result.stdout.strip()


def build(args: argparse.Namespace) -> Path:
    source = Path(str(args.source)).resolve()
    runtime = Path(str(args.runtime)).resolve()
    output = Path(str(args.output)).resolve()
    if args.update_parts_only and args.release_mode:
        raise BuildError("--update-parts-only is for unsigned local updates")
    if args.release_mode:
        if not os.environ.get(args.signing_key_env):
            raise BuildError(
                f"--release-mode requires signing key environment {args.signing_key_env}"
            )
        verify_release_source(source, str(args.revision))
    package: Path = output / PLATFORM / str(args.shape)
    if package.exists():
        shutil.rmtree(package)
    version_root = package / "versions" / safe_version_id(args.version, args.revision)
    copy_application(source, version_root / "app", args.shape, platform=PLATFORM)
    history = getattr(args, "history_source", None)
    write_build_history(Path(history) if history else source, version_root / "app", args.revision)
    runtime_cache = Path(str(args.runtime_cache)).resolve() if args.runtime_cache else None
    prepare_runtime(
        runtime, version_root / "runtime", app_source=source, shape=args.shape, cache=runtime_cache
    )
    compile_hosts(source, version_root / "runtime", version=args.version)
    python_host = version_root / "runtime" / "vBot.Python.exe"
    if args.shape != "server":
        # The Python host reads the packaged paths without opening a native error dialog.
        run_tool(
            [
                str(python_host),
                "-c",
                "from desktop.main import load_webview; load_webview()",
            ],
            timeout=30,
        )
    compile_bytecode(version_root, python_host)
    for filename in ("vBot.exe", "vBot.GUI.exe"):
        shutil.copy2(version_root / "runtime" / filename, package / filename)
    manifest = write_manifest(
        version_root,
        version=args.version,
        revision=args.revision,
        platform=PLATFORM,
        shape=args.shape,
        channel=args.channel,
        committed_at=args.committed_at or commit_time(source, args.revision),
    )
    artifacts = output / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        version_root / "runtime" / INVENTORY_NAME,
        artifacts / f"vbot-{PLATFORM}-{args.shape}-runtime-inventory.json",
    )
    archive = artifacts / package_name(args.shape, PLATFORM)
    archives = write_update_archives(
        version_root,
        archive,
        manifest,
        release_mode=args.release_mode,
        split_packages=args.split_packages,
        update_parts_only=args.update_parts_only,
    )
    public_key = ""
    if args.release_mode:
        for item in archives:
            public_key = sign_archive(
                item,
                args.signing_key_env,
                fallback=lambda archive, signature, key_environment: _sign_with_packaged_runtime(
                    python_host, archive, signature, key_environment
                ),
            )
    write_release_identity(
        artifacts, manifest, split_packages=not args.update_parts_only and len(archives) > 1
    )
    (artifacts / "release-public-key.txt").write_text(
        public_key + "\n", encoding="ascii", newline="\n"
    )
    return package


def parser() -> argparse.ArgumentParser:
    value = argparse.ArgumentParser(description=__doc__)
    value.add_argument("--source", required=True)
    value.add_argument("--history-source", help="Git checkout for an exported --source tree")
    value.add_argument("--runtime", required=True)
    value.add_argument("--output", required=True)
    value.add_argument("--shape", required=True, choices=SHAPES)
    value.add_argument("--version", required=True)
    value.add_argument("--revision", required=True)
    value.add_argument(
        "--committed-at",
        help="The revision's commit time (ISO 8601); read from --source's Git history by default",
    )
    value.add_argument("--release-mode", action="store_true")
    format_group = value.add_mutually_exclusive_group()
    format_group.add_argument(
        "--split-packages", action="store_true", help="Build split archives alongside the full ZIP"
    )
    format_group.add_argument(
        "--update-parts-only",
        action="store_true",
        help="Build only split archives for an unsigned local update",
    )
    value.add_argument("--channel", choices=CHANNELS, default="release")
    value.add_argument("--signing-key-env", default="VBOT_RELEASE_SIGNING_KEY")
    value.add_argument(
        "--runtime-cache", help="Reuse a prepared runtime from this directory (local builds)"
    )
    return value


def main(argv: Sequence[str] | None = None) -> int:
    try:
        package = build(parser().parse_args(argv))
    except BuildError as exc:
        print(f"Windows package build failed: {exc}", file=sys.stderr)
        return 1
    print(package)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
