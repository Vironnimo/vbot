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
import shutil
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
    Installation,
    load_installation,
    operations,
    package_name,
    read_json,
)
from core.utils.processes import foreign_job
from scripts.package_build import version_id

CHECKOUT = Path(__file__).resolve().parent.parent
PLATFORM = "windows-x86_64"
#: Outside the checkout, so the exported source tree never meets Ruff, mypy or pytest.
WORK_ROOT = Path.home() / ".cache" / "vbot-deploy"
#: Kept across runs: preparing the runtime's locked dependencies is the slowest build step.
RUNTIME_CACHE = WORK_ROOT / "runtime-cache"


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
        with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
            archive.extractall(destination, filter="data")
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
    result = subprocess.run([str(part) for part in command], cwd=cwd, check=False)
    if result.returncode != 0:
        raise DeployError(f"{Path(str(command[0])).name} exited with {result.returncode}")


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


def _check_activation(install: Installation, target: str) -> None:
    """Check the latest switch to this version, including an interrupted normal start."""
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


def deploy(install_root: Path, *, keep_build: bool) -> int:
    started = time.monotonic()

    def step(message: str) -> None:
        print(f"[{time.monotonic() - started:6.1f}s] {message}", flush=True)

    try:
        install = load_installation(install_root)
    except (OSError, ApplicationError) as error:
        raise DeployError(f"no vBot installation at {install_root}: {error}") from error
    revision = _committed_revision()

    project = tomllib.loads(_git("show", f"{revision}:pyproject.toml"))
    version = str(project["project"]["version"])
    target = version_id(version, revision)
    active = install.version()
    if target == active.name:
        _check_activation(install, target)
        step(f"{target} is already the active version of {install.root}")
        return 0

    declarations = project.get("tool", {}).get("vbot", {}).get("package", {})
    target_protocol = declarations.get("split-package-protocol")
    split = False
    if type(target_protocol) is int and target_protocol == SPLIT_PACKAGE_PROTOCOL:
        try:
            manifest = read_json(active / "release.json", limit=32 * 1024**2)
        except ApplicationError as error:
            raise DeployError(str(error)) from error
        active_protocol = manifest.get("split_package_protocol")
        split = type(active_protocol) is int and active_protocol == SPLIT_PACKAGE_PROTOCOL

    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"{revision[:12]}-", dir=WORK_ROOT))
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

    step(f"Installing into {install.root}")
    warning = confinement_warning()
    if warning:
        print(f"deploy_local: warning: {warning}", file=sys.stderr, flush=True)
    # Keep both archives available until the updater has finished using them.
    env = os.environ.copy()
    env.pop("VBOT_UPDATE_HANDOFF", None)
    # Outside the checkout, so nothing of the development checkout applies to the installation.
    result = subprocess.run(
        [str(install.root / "vBot.exe"), "update", "--package", str(archive)],
        cwd=Path.home(),
        check=False,
        env=env,
    )
    if result.returncode != 0:
        step(f"Update failed with exit code {result.returncode}; build kept in {work}")
        return result.returncode
    if install.version().name != target:
        raise DeployError(
            f"The update returned success but {target} is not active; build kept in {work}"
        )
    _check_activation(install, target)
    if not keep_build:
        shutil.rmtree(work)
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
        help=f"Keep the export and package files in {WORK_ROOT}",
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


if __name__ == "__main__":
    raise SystemExit(main())
