"""An OS-leased Claude Code project for one reusable native conversation."""

from __future__ import annotations

import errno
import os
import re
import stat
import sys
import unicodedata
import uuid
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from core.utils.file_lock import acquire_file_lock
from core.utils.file_status import is_dir_strict, is_link_status
from core.utils.logging import get_logger
from core.utils.owner_only import restrict_directory_to_owner, restrict_to_owner

_LOGGER = get_logger("providers.claude_agent")
_LEASE = ".vbot-lease"
_WORKSPACE = re.compile(r"vbot-[0-9a-f]{32}")
_SESSION = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_RESULT = re.compile(
    r"[a-zA-Z0-9_-]{1,64}\.(?:json|txt)"
    r"|mcp-vbot-blob-[0-9]{13}-[a-zA-Z0-9]{6}\.(?:jpg|png|webp)"
)


def _directory(path: Path) -> os.stat_result:
    info = path.lstat()
    if is_link_status(info) or not stat.S_ISDIR(info.st_mode) or path.resolve(strict=True) != path:
        raise OSError("Expected an unlinked Claude Code directory")
    return info


def _file(path: Path) -> os.stat_result:
    info = path.lstat()
    if is_link_status(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("Expected an unlinked Claude Code file")
    return info


def prepare_working_directory(directory: Path) -> None:
    """The common private root also serves as cwd for non-persistent calls."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _directory(directory)
    restrict_directory_to_owner(directory)


def _projects() -> Path:
    # Changing CLAUDE_CONFIG_DIR would also change the location of .claude.json.
    try:
        config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    except RuntimeError as error:
        raise OSError("Claude Code's home directory is unavailable") from error
    if not config.is_absolute() or not unicodedata.is_normalized("NFC", str(config)):
        raise OSError("Ambiguous Claude Code config directory")
    _directory(config)
    return config / "projects"


def _project_name(cwd: Path) -> str:
    from claude_agent_sdk import project_key_for_directory

    # Claude Code applies a runtime-specific hash above 200 characters. Avoid
    # long paths and ambiguous Unicode normalization rather than guessing.
    value = str(cwd)
    if (
        len(value) > 200
        or not unicodedata.is_normalized("NFC", value)
        or any(ord(c) > 0xFFFF for c in value)
        or (sys.platform == "win32" and value.startswith("\\\\"))
    ):
        raise OSError("Ambiguous Claude Code project name")
    name = project_key_for_directory(cwd)
    if not name.endswith(f"-{cwd.name}") or not re.fullmatch("[a-zA-Z0-9-]+", name):
        raise OSError("Unexpected Claude Code project name")
    return name


def _proof(cwd: Path, project: Path) -> bytes:
    # A matching name alone never authorizes cleanup inside ~/.claude.
    local, native = _directory(cwd), _directory(project)
    return (
        f"vbot-claude-1\n{cwd}\n{local.st_dev}:{local.st_ino}\n{native.st_dev}:{native.st_ino}\n"
    ).encode()


def _rmdir(directory: Path) -> None:
    try:
        directory.rmdir()
    except OSError as exc:
        # Leave foreign files and links alone, even inside an owned project.
        if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
            raise


def _unlink_regular(path: Path) -> None:
    info = path.lstat()
    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not is_link_status(info):
        path.unlink(missing_ok=True)


def _remove_results(session: Path) -> None:
    # Claude Code stores MCP images and large Results beside the transcript. A fork
    # can still refer to the original path, so keep it until the cache closes.
    if not is_dir_strict(session, follow_symlinks=False):
        return
    results = session / "tool-results"
    if is_dir_strict(results, follow_symlinks=False):
        for path in results.iterdir():
            if _RESULT.fullmatch(path.name):
                _unlink_regular(path)
        _rmdir(results)
    _rmdir(session)


@dataclass(slots=True)
class NativeCache:
    """Keep login state untouched while isolating Claude Code's cwd-derived transcript."""

    cwd: Path
    _project: Path
    _lease: BinaryIO
    _ownership: bytes

    @classmethod
    def create(cls, directory: Path) -> NativeCache | None:
        """Allocate both directories exclusively. On failure use non-persistent Claude."""
        if os.environ.get("CLAUDE_CODE_PROJECT_DIR_NAME"):
            return None
        try:
            prepare_working_directory(directory)
            cwd = directory / f"vbot-{uuid.uuid4().hex}"
            name = _project_name(cwd)
            projects = _projects()
            projects.mkdir(mode=0o700, exist_ok=True)
            _directory(projects)
            cls.sweep(directory)
            project = projects / name
            with ExitStack() as rollback:
                cwd.mkdir(mode=0o700)
                rollback.callback(_rmdir, cwd)
                restrict_directory_to_owner(cwd)
                project.mkdir(mode=0o700)
                rollback.callback(_rmdir, project)
                restrict_directory_to_owner(project)
                marker = project / _LEASE
                lease = marker.open("x+b")
                rollback.callback(marker.unlink, missing_ok=True)
                rollback.callback(lease.close)
                restrict_to_owner(marker)
                acquire_file_lock(lease.fileno())
                proof = _proof(cwd, project)
                lease.write(proof)
                lease.flush()
                cache = cls(cwd, project, lease, proof)
                rollback.pop_all()
                return cache
        except OSError, ValueError:
            _LOGGER.debug("Claude Code transcript cache was unavailable")
            return None

    @classmethod
    def sweep(cls, directory: Path) -> None:
        """Reclaim crash leftovers only after proving ownership and taking the OS lock."""
        try:
            _directory(directory)
            projects = _projects()
            _directory(projects)
            for cwd in directory.iterdir():
                if not _WORKSPACE.fullmatch(cwd.name):
                    continue
                try:
                    project = projects / _project_name(cwd)
                    proof = _proof(cwd, project)
                    marker = project / _LEASE
                    expected = _file(marker)
                    with marker.open("r+b") as lease:
                        if not os.path.samestat(expected, os.fstat(lease.fileno())):
                            continue
                        acquire_file_lock(lease.fileno())
                        if lease.read(len(proof) + 1) == proof:
                            cls(cwd, project, lease, proof).close()
                except OSError:
                    # Active leases, inaccessible entries and concurrent removal.
                    continue
        except OSError, ValueError:
            _LOGGER.debug("Claude Code transcript sweep was unavailable")

    def _owned(self) -> bool:
        return (
            not self._lease.closed
            and _proof(self.cwd, self._project) == self._ownership
            and os.path.samestat(_file(self._project / _LEASE), os.fstat(self._lease.fileno()))
        )

    def transcript(self, session_id: str) -> Path | None:
        """Return a native transcript only while it belongs to this active lease."""
        if not _SESSION.fullmatch(session_id):
            return None
        try:
            if (
                not os.environ.get("CLAUDE_CODE_PROJECT_DIR_NAME")
                and _projects() == self._project.parent
                and self._owned()
            ):
                path = self._project / f"{session_id}.jsonl"
                _file(path)
                return path
        except OSError:
            pass
        return None

    def _prune(self, keep: str | None) -> None:
        for path in self._project.iterdir():
            if keep is None and _SESSION.fullmatch(path.name):
                _remove_results(path)
            elif path.suffix == ".jsonl" and path.stem != keep and _SESSION.fullmatch(path.stem):
                _unlink_regular(path)

    def retain(self, session_id: str) -> None:
        """Drop superseded forks only once Claude has written the new one."""
        if self.transcript(session_id) is not None:
            try:
                self._prune(session_id)
            except OSError:
                _LOGGER.debug("Claude Code transcript pruning was deferred")

    def close(self) -> None:
        """Release the lock even when cleanup has to wait for another sweep."""
        try:
            try:
                if not self._owned():
                    return
                self._prune(None)
            finally:
                self._lease.close()
            (self._project / _LEASE).unlink(missing_ok=True)
            _rmdir(self._project)
            _rmdir(self.cwd)
        except OSError:
            _LOGGER.debug("Claude Code transcript cleanup was deferred")
