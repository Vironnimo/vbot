"""Install the committed HEAD into a local Windows installation, without a push.

Builds an update package for the installation's shape from an exact export of
HEAD (``git archive``, so ignored and untracked files never ship). Installations
that support split packages get an app archive and an uncompressed sibling
runtime archive for when the installed runtime cannot be reused. Older
installations get the full archive. ``vBot.exe update --package`` runs the
installation's own transactional update, with server stop, data snapshot,
verification start and rollback. The package reports channel ``main``; once CI
publishes the same commit, the installation's ``vbot update`` finds it already
installed. Uncommitted changes to tracked files are refused, because they would
not be part of the package.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from collections.abc import Sequence
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cli.application.package_parts import SPLIT_PACKAGE_PROTOCOL, part_name
from cli.application.state import (
    ApplicationError,
    ApplicationLockBusyError,
    Installation,
    contained,
    exclusive,
    load_installation,
    operations,
    package_name,
    read_json,
    write_json,
)
from core.utils.file_status import exists_strict, is_link_status
from core.utils.processes import foreign_job
from core.utils.tree_move import remove_tree
from scripts.package_build import BuildError, version_id

CHECKOUT = Path(__file__).resolve().parent.parent
PLATFORM = "windows-x86_64"
#: Outside the checkout, so the exported source tree never meets Ruff, mypy or pytest.
WORK_ROOT = Path.home() / ".cache" / "vbot-deploy"
#: Kept across runs: preparing the runtime's locked dependencies is the slowest build step.
RUNTIME_CACHE = WORK_ROOT / "runtime-cache"
BUILD_RETENTION_SECONDS = 24 * 60 * 60
BUILD_NAME = re.compile(r"[0-9a-f]{12}-[a-z0-9_]+")


class DeployError(RuntimeError):
    """The package cannot be built or installed."""


def _default_install_root() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "Programs/vBot"


def _git(*args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(CHECKOUT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if result.returncode != 0:
        raise DeployError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def _committed_revision() -> str:
    changed = _git("status", "--porcelain", "--untracked-files=no").splitlines()
    if changed:
        listed = "\n  ".join(changed[:10])
        more = f"\n  ... and {len(changed) - 10} more" if len(changed) > 10 else ""
        raise DeployError(
            "uncommitted changes would not be part of the package; commit them first:\n  "
            + listed
            + more
        )
    return _git("rev-parse", "HEAD").strip()


def _export_revision(revision: str, destination: Path) -> None:
    destination.mkdir(parents=True)
    with subprocess.Popen(
        ["git", "-C", str(CHECKOUT), "archive", "--format=tar", revision], stdout=subprocess.PIPE
    ) as process:
        assert process.stdout is not None
        try:
            with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
                archive.extractall(destination, filter="data")
        except tarfile.TarError as error:
            raise DeployError(
                f"cannot extract git archive {revision} into {destination}: {error}"
            ) from error
        # tarfile stops at the end-of-archive marker; git still writes the record padding
        # after it and fails on a closed pipe unless the rest is read.
        process.stdout.read()
    if process.returncode != 0:
        raise DeployError(f"git archive {revision} failed")
    # The digest-locked search engine is verified again when the package collects it;
    # reusing the checkout's copy only saves the download.
    native = CHECKOUT / "resources" / "native"
    if native.is_dir():
        shutil.copytree(native, destination / "resources" / "native")


def _run(command: Sequence[str | Path], *, cwd: Path) -> None:
    args = [str(part) for part in command]
    result = subprocess.run(args, cwd=cwd, check=False)
    if result.returncode != 0:
        raise DeployError(
            f"{subprocess.list2cmdline(args)} exited with {result.returncode} in {cwd}"
        )


def _build_webui(source: Path) -> None:
    npm = shutil.which("npm")
    if npm is None:
        raise DeployError("npm is required to build the WebUI")
    webui = source / "webui"
    _run([npm, "ci", "--prefer-offline", "--no-audit", "--no-fund"], cwd=webui)
    _run([npm, "run", "build"], cwd=webui)


def confinement_warning() -> str | None:
    """Explain the risk when this runs inside another application's Windows Job.

    A coding agent's shell typically does: every process it starts, including an
    update worker and the server that worker restarts, ends when that application
    closes. The installation's update hands the worker to the vBot tray, which
    runs outside the Job; an installed version older than that handoff does not.
    """
    try:
        job = foreign_job()
    except OSError as error:
        return f"could not inspect the Windows Job of this process ({error})"
    if job is None or not job.confines_children:
        return None
    return (
        f"this runs inside the Windows Job of {job.name} (pid {job.pid}), which ends every "
        "process in it when that application closes. The installation hands the update to "
        "the vBot tray, outside that Job; an installed vBot older than that handoff restarts "
        f"its server inside the Job instead, so restart the server from the tray before "
        f"closing {job.name}."
    )


def _check_activation(install: Installation, target: str, revision: str) -> None:
    """Verify the active release identity and the last switch to this version."""
    manifest_path = contained(install.version(target), "release.json")
    try:
        manifest = read_json(manifest_path, limit=32 * 1024**2)
    except ApplicationError as error:
        raise DeployError(
            f"cannot confirm the active release at {manifest_path}: {error}"
        ) from error
    if manifest.get("version_id") != target or manifest.get("revision") != revision:
        raise DeployError(f"{manifest_path} does not identify {target} at commit {revision}")
    for update in operations(install):
        if (
            update.candidate_version == target
            and update.previous_version != target
            and update.restart
        ):
            if update.phase != "completed":
                raise DeployError(
                    f"{target} is active, but update {update.id} is {update.phase}. "
                    f"Inspect it with vbot update status {update.id}"
                )
            break


def _warn(message: str) -> None:
    print(f"deploy_local: warning: {message}", file=sys.stderr, flush=True)


def _discard(path: Path, *, within: Path) -> None:
    try:
        remove_tree(path, within=within)
    except (OSError, ValueError) as error:
        _warn(f"could not clean up {path}: {error}")


def _package_may_be_needed(install: Installation, work: Path, *, returned: bool) -> bool:
    # The updater records the resolved path of the ZIP it was asked to install.
    work_root = work.resolve()
    matches = [
        operation
        for operation in operations(install)
        if operation.package and Path(operation.package).is_relative_to(work_root)
    ]
    # An attempted launch without a recorded exit may still be admitting its update.
    return any(not operation.terminal for operation in matches) or (not matches and not returned)


def _cached_handoff_may_be_pending(work: Path) -> bool:
    handoff = contained(work, "update.json")
    if not exists_strict(handoff):
        return False
    record = read_json(handoff)
    install_path = record.get("install")
    if not isinstance(install_path, str) or not Path(install_path).is_absolute():
        raise DeployError("invalid installation path in the cached update record")
    root = Path(install_path)
    settled = record.get("settled") is True
    if not exists_strict(contained(root, "application.json"), follow_symlinks=False):
        # Uninstall can leave the root and an empty operations directory. A
        # surviving operation record still needs the installation to interpret it.
        directory = contained(root, "operations")
        try:
            return any(path.match("*.json") for path in directory.iterdir())
        except FileNotFoundError:
            return False
    # A retry may have used this ZIP after the original launch settled.
    install = load_installation(root)
    return _package_may_be_needed(install, work, returned=settled or record.get("returned") is True)


def _prune_builds() -> None:
    cutoff = time.time() - BUILD_RETENTION_SECONDS
    try:
        builds = contained(WORK_ROOT, "builds")
        entries = list(builds.iterdir())
    except FileNotFoundError:
        return
    except (ApplicationError, OSError) as error:
        _warn(f"could not inspect cached builds in {WORK_ROOT}: {error}")
        return
    for work in entries:
        if not BUILD_NAME.fullmatch(work.name):
            continue
        try:
            status = work.lstat()
            if (
                status.st_mtime >= cutoff
                or is_link_status(status)
                or not stat.S_ISDIR(status.st_mode)
            ):
                continue
            with exclusive(work, "build", create_root=False):
                if _cached_handoff_may_be_pending(work):
                    continue
            # This directory name is private to the original build and is never reused.
            _discard(work, within=builds)
        except ApplicationLockBusyError, FileNotFoundError:
            continue
        except (ValueError, DeployError, OSError) as error:
            _warn(f"could not check cached build {work}: {error}")


def _run_update(install: Installation, archive: Path, *, handoff: Path | None) -> tuple[int, bool]:
    launcher = install.root / "vBot.exe"
    command = [str(launcher), "update", "--package", str(archive.resolve())]
    env = os.environ.copy()
    # Wait for the updater even when deploy runs inside an Agent's command.
    env.pop("VBOT_UPDATE_HANDOFF", None)
    # Outside the checkout, so its development defaults never reach the installation.
    cwd = Path.home()
    record = {"install": str(install.root), "returned": False}
    # Publish before spawning because the updater can outlive this process.
    if handoff is not None:
        try:
            write_json(handoff, record)
        except OSError as error:
            raise DeployError(
                f"could not record the update handoff at {handoff}: {error}"
            ) from error
    try:
        process = subprocess.Popen(command, cwd=cwd, env=env)
    except OSError as error:
        if handoff is not None:
            try:
                write_json(handoff, {**record, "settled": True})
            except OSError as cleanup_error:
                _warn(f"could not settle the unstarted update record at {handoff}: {cleanup_error}")
        raise DeployError(f"could not start the updater at {launcher}: {error}") from error

    with process as updater:
        exit_code = updater.wait()
    if handoff is None:
        return exit_code, False

    try:
        packages_needed = _package_may_be_needed(install, handoff.parent, returned=True)
    except (ApplicationError, OSError) as error:
        _warn(f"could not check the installed updater's package use: {error}")
        packages_needed = True
    try:
        write_json(handoff, {**record, "returned": True, "settled": not packages_needed})
    except OSError as error:
        _warn(f"could not settle the cached update record at {handoff}: {error}")
    return exit_code, packages_needed


def deploy(install_root: Path, *, keep_build: bool) -> int:
    started = time.monotonic()

    def step(message: str) -> None:
        print(f"[{time.monotonic() - started:6.1f}s] {message}", flush=True)

    try:
        install = load_installation(install_root)
    except (OSError, ApplicationError) as error:
        raise DeployError(f"no vBot installation at {install_root}: {error}") from error
    revision = _committed_revision()

    try:
        project = tomllib.loads(_git("show", f"{revision}:pyproject.toml"))
        version = project["project"]["version"]
        if not isinstance(version, str):
            raise ValueError("project.version must be a string")
        target = version_id(version, revision)
        declarations = project.get("tool", {}).get("vbot", {}).get("package", {})
        target_protocol = declarations.get("split-package-protocol")
    except (AttributeError, KeyError, TypeError, ValueError, BuildError) as error:
        raise DeployError(
            f"invalid package metadata in {revision}:pyproject.toml: {error}"
        ) from error
    _prune_builds()
    active = install.version()
    if target == active.name:
        _check_activation(install, target, revision)
        step(f"{target} is already the active version of {install.root}")
        return 0

    split = False
    if type(target_protocol) is int and target_protocol == SPLIT_PACKAGE_PROTOCOL:
        try:
            manifest = read_json(contained(active, "release.json"), limit=32 * 1024**2)
        except ApplicationError as error:
            raise DeployError(str(error)) from error
        active_protocol = manifest.get("split_package_protocol")
        split = type(active_protocol) is int and active_protocol == SPLIT_PACKAGE_PROTOCOL

    destination = contained(WORK_ROOT, "kept" if keep_build else "builds")
    destination.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"{revision[:12]}-", dir=destination))
    with exclusive(work, "build"):
        source = work / "source"
        output = work / "build"
        step(f"Exporting {revision[:12]} into {work}")
        _export_revision(revision, source)
        if install.install_shape != "desktop-client":
            step("Building the WebUI")
            _build_webui(source)
        name = package_name(install.install_shape, PLATFORM)
        command: list[str | Path] = [
            sys.executable,
            source / "scripts" / "build_windows.py",
            "--source",
            source,
            "--runtime",
            sys.base_prefix,
            "--output",
            output,
            "--shape",
            install.install_shape,
            "--version",
            version,
            "--revision",
            revision,
            # The exported source has no Git history to read it from.
            "--history-source",
            CHECKOUT,
            "--committed-at",
            _git("show", "-s", "--format=%cI", revision).strip(),
            "--channel",
            "main",
            "--runtime-cache",
            RUNTIME_CACHE,
        ]
        if split:
            command.append("--update-parts-only")
            name = part_name(name, "app")
        archive = output / "artifacts" / name
        step(f"Building the {install.install_shape} {'split ' if split else ''}package {target}")
        _run(command, cwd=source)
        handoff = None if keep_build else work / "update.json"
        if handoff is not None:
            # The archive can be retried even if this invocation fails before launching.
            write_json(handoff, {"install": str(install.root), "settled": True})
            _discard(source, within=work)
            _discard(output / PLATFORM, within=work)

        # A long build must not overwrite an intervening update with an older
        # local package, or use a package selected for a different installation.
        current = load_installation(install.root)
        if current != install or current.version() != active:
            raise DeployError(
                f"the installation at {install.root} changed during the build. "
                f"No update started. Check the active version before retrying. Build kept in {work}"
            )
        step(f"Installing into {install.root}")
        warning = confinement_warning()
        if warning:
            _warn(warning)
        exit_code, packages_needed = _run_update(install, archive, handoff=handoff)
        if exit_code != 0:
            step(f"Update failed with exit code {exit_code}; build kept in {work}")
            return exit_code
        if install.version().name != target:
            raise DeployError(
                f"The update returned success but {target} is not active; build kept in {work}"
            )
        _check_activation(install, target, revision)
    if keep_build or packages_needed:
        step(f"Build kept in {work}")
    else:
        _discard(work, within=destination)
    step(f"Installed {target}")
    return 0


def parser() -> argparse.ArgumentParser:
    value = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    value.add_argument(
        "--install",
        type=Path,
        default=_default_install_root(),
        help="Installation root (default: %%LOCALAPPDATA%%\\Programs\\vBot)",
    )
    value.add_argument(
        "--keep-build",
        action="store_true",
        help=f"Keep this build in {WORK_ROOT / 'kept'} and report its path",
    )
    return value


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if sys.platform != "win32":
        print("deploy_local: only Windows installations are supported", file=sys.stderr)
        return 1
    try:
        return deploy(args.install, keep_build=args.keep_build)
    except (DeployError, ApplicationError, OSError) as error:
        print(f"deploy_local: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(
            "deploy_local: interrupted. If the updater started, check vbot update status.",
            file=sys.stderr,
        )
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
