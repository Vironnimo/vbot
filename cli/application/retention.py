"""Remove application versions and downloads that nothing can still use.

Every update adds a complete version (runtime, dependencies and WebUI), so
versions accumulate. After an update completes, the worker retires every
complete version outside the needed set:

- the active version;
- versions named by operations since the last one that changed the active
  version, including that operation's previous version as a known-good
  fallback, and by every unfinished operation;
- the current channel's automatically prepared candidate;
- versions that a private Python environment is based on (the managed speech
  and embedding environments);
- versions a running process of this installation uses: its executable, or,
  for the root bootstraps, a module it has loaded.

A vBot process that cannot be inspected keeps every version. Retiring renames
a version below ``staging/`` while the worker holds the operation lock, so no
version can be activated, created or started concurrently. Deleting the
renamed trees happens afterwards, outside the lock. A tree that cannot be
renamed or completely deleted stays for the next cleanup. Cleanup never
changes an operation's outcome.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
from collections.abc import Iterable
from pathlib import Path

import psutil  # type: ignore[import-untyped]

from cli.application.packages import RELEASE_STAGING_PREFIX
from cli.application.preparation import WORKSPACE_NAME, retained_version
from cli.application.state import (
    NATIVE_HOST_NAMES,
    ApplicationError,
    ApplicationLockBusyError,
    Installation,
    Operation,
    contained,
    exclusive,
    operations,
)
from core.utils.file_status import is_dir_strict, is_file_strict, is_link_status, stat_or_none
from core.utils.ids import is_safe_id

_LOGGER = logging.getLogger("vbot.application.retention")
_RETIRED_PREFIX = "retired-"


class _UndecidableError(Exception):
    """Whether a version is still used cannot be established."""


def retire_unneeded(install: Installation) -> list[Path]:
    """Move unneeded versions and finished downloads below ``staging/``.

    The caller holds the preparation and operation locks and passes the result
    to ``remove_retired`` after releasing them. Never raises.
    """
    return retire(install)[0]


def retire(
    install: Installation, *, damaged_candidate: str | None = None
) -> tuple[list[Path], bool]:
    """Retire unused files under both locks and report whether cleanup was complete."""
    try:
        staging = contained(install.root, "staging")
        # Trees an interrupted cleanup already moved out of use.
        retired = sorted(
            path
            for path in (staging.iterdir() if is_dir_strict(staging) else ())
            if path.name.startswith(_RETIRED_PREFIX)
        )
    except Exception:
        _LOGGER.warning("Application version cleanup was skipped", exc_info=True)
        return [], False
    earlier = len(retired)
    try:
        history = operations(install)
    except Exception as exc:
        _LOGGER.warning("Application cleanup kept versions and downloads (reason=%s)", exc)
        return retired, False
    complete = True
    try:
        needed = _needed_versions(install, history, damaged_candidate)
        for version in _plain_directories(contained(install.root, "versions")):
            if os.path.normcase(version.name) not in needed and (
                version.name == damaged_candidate or is_file_strict(version / "release.json")
            ):
                complete = _retire(version, staging, retired) and complete
        if len(retired) > earlier:
            _LOGGER.info("Retired unneeded application versions (count=%d)", len(retired) - earlier)
    except _UndecidableError as exc:
        complete = False
        _LOGGER.warning("Application version cleanup kept every version (reason=%s)", exc)
    except Exception:
        complete = False
        _LOGGER.warning("Application version cleanup stopped early", exc_info=True)
    try:
        pending = [operation for operation in history if not operation.terminal]
        unfinished = {operation.id for operation in pending}
        for download in _plain_directories(contained(install.root, "downloads")):
            if download.name not in unfinished:
                complete = _retire(download, staging, retired) and complete
        # Only the automatic preparation worker uses this extraction workspace.
        temporary = contained(install.root, f"staging/{WORKSPACE_NAME}")
        if is_dir_strict(temporary):
            complete = _retire(temporary, staging, retired) and complete
        # Staging holds the preparation lock, so no explicit extraction can be
        # using these private directories now.
        for temporary in _plain_directories(staging, prefix=RELEASE_STAGING_PREFIX):
            complete = _retire(temporary, staging, retired) and complete
        # Earlier versions' `update activate` zipped the prepared version here and
        # never removed the archive.
        selected = {os.path.normcase(operation.package or "") for operation in pending}
        for archive in _activation_archives(staging):
            if os.path.normcase(str(archive.resolve())) not in selected:
                complete = _retire(archive, staging, retired) and complete
    except Exception:
        complete = False
        _LOGGER.warning("Application download and staging cleanup stopped early", exc_info=True)
    return retired, complete


def remove_retired(install: Installation, paths: Iterable[Path]) -> bool:
    """Delete retired trees and files; whatever remains is retried by the next cleanup."""
    if not paths:
        return True
    # A new preparation can pick up the same trees while the update worker
    # finalizes its checkpoint. Concurrent rmtree calls can fail on Windows.
    try:
        with exclusive(install.root, "retention", create_root=False):
            return _remove_retired(install, paths)
    except ApplicationLockBusyError:
        _LOGGER.debug("Another worker is removing retired application files")
    except (ApplicationError, OSError) as exc:
        _LOGGER.warning("Deferred application cleanup (error=%s)", exc)
    return False


def _remove_retired(install: Installation, paths: Iterable[Path]) -> bool:
    complete = True
    for path in paths:
        try:
            if not path.name.startswith(_RETIRED_PREFIX) or path != contained(
                install.root, f"staging/{path.name}"
            ):
                raise ApplicationError("Retired application files must be inside staging")
            if path.is_file():
                path.unlink()
            else:
                shutil.rmtree(path)
        except FileNotFoundError:
            pass
        except (ApplicationError, OSError) as exc:
            complete = False
            _LOGGER.warning("Deferred retired application files (path=%s error=%s)", path, exc)
    return complete


def _retire(path: Path, staging: Path, retired: list[Path]) -> bool:
    staging.mkdir(exist_ok=True)
    target = staging / f"{_RETIRED_PREFIX}{path.parent.name}-{path.name}"
    suffix = 0
    while target.exists():
        suffix += 1
        target = staging / f"{_RETIRED_PREFIX}{path.parent.name}-{path.name}-{suffix}"
    try:
        path.rename(target)
    except OSError as exc:
        # Windows refuses to rename a tree that is still open, e.g. a working directory.
        _LOGGER.warning("Application version cleanup deferred a tree (path=%s error=%s)", path, exc)
        return False
    retired.append(target)
    return True


def _activation_archives(staging: Path) -> list[Path]:
    """The ``<version id>.zip`` files directly below ``staging/``, never links."""
    if not staging.is_dir():
        return []
    return [
        path
        for path in sorted(staging.glob("*.zip"))
        if is_safe_id(path.stem) and path.is_file() and not path.is_symlink()
    ]


def _plain_directories(root: Path, *, prefix: str = "") -> list[Path]:
    """Managed entries only: safe names, real directories, never links or junctions."""
    if not is_dir_strict(root):
        return []
    return [
        path
        for path in sorted(root.iterdir())
        if path.name.startswith(prefix)
        and is_safe_id(path.name)
        and (status := stat_or_none(path, follow_symlinks=False)) is not None
        and stat.S_ISDIR(status.st_mode)
        and not is_link_status(status)
    ]


def _needed_versions(
    install: Installation, history: list[Operation], damaged_candidate: str | None
) -> set[str]:
    try:
        needed = {install.version().name}
        needed |= _operation_versions(install, history)
        needed |= _environment_versions(install)
        prepared = retained_version(install)
        # A failed status write can leave this exact damaged preparation marked ready.
        # Active versions and every other independent retention reason still apply.
        if prepared is not None and prepared != damaged_candidate:
            needed.add(prepared)
    except (OSError, ValueError) as exc:
        raise _UndecidableError(str(exc)) from exc
    # Windows names the same directory in any letter case.
    return {os.path.normcase(version) for version in needed | _running_versions(install)}


def _operation_versions(install: Installation, history: list[Operation]) -> set[str]:
    needed: set[str] = set()
    changed_active = False
    # Admission resolves the package path before recording it.
    versions = contained(install.root, "versions").resolve()
    for operation in history:  # newest first
        named = {operation.previous_version, operation.candidate_version} - {None}
        if not changed_active or not operation.terminal:
            needed |= {str(version) for version in named}
        if not operation.terminal and operation.package is not None:
            selected = Path(operation.package)
            if selected.parent == versions:
                needed.add(selected.name)
        if (
            operation.phase == "completed"
            and operation.previous_version is not None
            and operation.candidate_version is not None
            and operation.previous_version != operation.candidate_version
        ):
            changed_active = True
    return needed


def _environment_versions(install: Installation) -> set[str]:
    configurations: list[Path] = []
    if install.server_data_directory is not None:
        from core.storage.layout import DataDirectoryLayout

        layout = DataDirectoryLayout(Path(install.server_data_directory))
        # glob suppresses directory-read errors; an incomplete inventory cannot
        # establish that a version's runtime is unused.
        for root in (layout.speech_engines, layout.embedding_engines):
            if is_dir_strict(root):
                configurations.extend(
                    path / "pyvenv.cfg" for path in root.iterdir() if is_dir_strict(path)
                )
    versions = contained(install.root, "versions").resolve()
    needed: set[str] = set()
    for configuration in configurations:
        try:
            lines = configuration.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            continue  # An engine folder without a virtual environment owns no runtime.
        for line in lines:
            key, _, value = line.partition("=")
            if key.strip().casefold() == "home":
                version = _version_of(Path(value.strip()).resolve(), versions)
                if version is not None:
                    needed.add(version)
    return needed


def _running_versions(install: Installation) -> set[str]:
    root = install.root.resolve()
    versions = contained(install.root, "versions").resolve()
    needed: set[str] = set()
    for process in psutil.process_iter(["name", "exe"]):
        executable = process.info.get("exe")
        if not executable:
            if str(process.info.get("name") or "").casefold() in NATIVE_HOST_NAMES:
                raise _UndecidableError(f"vBot process {process.pid} cannot be inspected")
            continue
        path = Path(executable)
        if not path.is_relative_to(root):
            continue
        version = _version_of(path, versions)
        if version is not None:
            needed.add(version)
            continue
        # A root bootstrap runs the version that was active when it started,
        # possibly for days; its loaded modules name that version.
        try:
            mapped = [Path(region.path) for region in process.memory_maps(grouped=True)]
        except psutil.NoSuchProcess:
            continue
        except (psutil.Error, OSError) as exc:
            raise _UndecidableError(f"vBot process {process.pid} cannot be inspected") from exc
        needed |= {
            version
            for version in (_version_of(item, versions) for item in mapped)
            if version is not None
        }
    return needed


def _version_of(path: Path, versions: Path) -> str | None:
    try:
        parts = path.relative_to(versions).parts
    except ValueError:
        return None
    return parts[0] if parts else None
