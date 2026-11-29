"""Read-only local inputs for the Project's existing repository parsers.

Working files always stay on the SSH host. Source and Skill readers need real
paths that outlive the scan (selected Profiles and Skill registries keep them),
so a Store owns immutable, content-addressed snapshots for its lifetime.
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import stat
import tomllib
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from threading import Lock
from typing import TYPE_CHECKING

from core.projects.instructions import MAIN_INSTRUCTION_FILES
from core.projects.sources.catalog import SOURCE_DEFINITIONS, folder_source_path
from core.utils.ids import is_reserved_name
from core.utils.ssh_authority import require_ssh_work, ssh_work_scope

if TYPE_CHECKING:
    from core.computers._sftp import SftpClient
    from core.computers.ssh import SshDirectory
    from core.projects.sources.profile import SourceSelection

_MAX_ENTRIES = 4096
_MAX_FILE = 4 * 1024 * 1024
_MAX_BYTES = 32 * 1024 * 1024


def with_source_access[R, **P](
    allowed: bool | SshDirectory, function: Callable[P, R], /, *args: P.args, **kwargs: P.kwargs
) -> R:
    """Limit nested synchronous reads inside the worker that resolves a Project."""
    with ssh_work_scope(allowed):
        return function(*args, **kwargs)


def require_source_access(directory: SshDirectory) -> None:
    try:
        require_ssh_work(directory)
    except PermissionError as error:
        from core.projects.projects import SshProjectAccessError

        raise SshProjectAccessError("This request cannot use an SSH Project.") from error


def relative_input(value: object) -> str:
    if not isinstance(value, str) or not value or "\\" in value:
        raise ValueError("SSH Project inputs require a repository-relative path using '/'.")
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or not path.parts
        or path.parts[0].startswith("~")
        or any(part == ".." or is_reserved_name(part) for part in path.parts)
    ):
        raise ValueError(f"Invalid SSH Project input path: {value!r}")
    return path.as_posix()


class SshProjectSources:
    """Caches the current read-only repository inputs separately from Project identity."""

    def __init__(self, parent: Path) -> None:
        self._parent = parent
        self._temp: TemporaryDirectory[str] | None = None
        self._latest: dict[tuple[SshDirectory, tuple[str, ...], tuple[str, ...]], Path] = {}
        self._lock = Lock()
        self._download_lock = Lock()

    def close(self) -> None:
        with self._download_lock, self._lock:
            if self._temp is not None:
                self._temp.cleanup()
                self._temp = None
            self._latest.clear()

    def source_path(self, directory: SshDirectory, file: Path) -> str:
        """Map recorded parser paths (also from an older scan) back to this host."""
        with self._lock:
            if self._temp is None:
                raise ValueError("The SSH Project source snapshot is unavailable.")
            version, *parts = file.relative_to(self._temp.name).parts
        if len(version) != 64 or not parts:
            raise ValueError("Invalid SSH Project source path.")
        return directory.resolve("/".join(parts))

    def cached(
        self,
        directory: SshDirectory,
        additional: Sequence[str],
        selections: Sequence[SourceSelection],
    ) -> Path | None:
        require_source_access(directory)
        key = self._key(directory, additional, selections)
        with self._lock:
            return self._latest.get(key)

    @staticmethod
    def _key(
        directory: SshDirectory, additional: Sequence[str], selections: Sequence[SourceSelection]
    ) -> tuple[SshDirectory, tuple[str, ...], tuple[str, ...]]:
        names = tuple(relative_input(name) for name in additional)
        folders = tuple(
            sorted(
                relative_input(folder)
                for source in selections
                if (folder := folder_source_path(source.id))
            )
        )
        return directory, names, folders

    def root(
        self,
        directory: SshDirectory,
        additional: Sequence[str],
        selections: Sequence[SourceSelection],
        *,
        refresh: bool = False,
    ) -> Path:
        require_source_access(directory)
        if not refresh and (current := self.cached(directory, additional, selections)) is not None:
            return current
        key = self._key(directory, additional, selections)
        with self._download_lock:
            if (
                not refresh
                and (current := self.cached(directory, additional, selections)) is not None
            ):
                return current
            if self._temp is None:
                self._parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                self._temp = TemporaryDirectory(prefix="ssh-project-", dir=self._parent)
            home = Path(self._temp.name)
            # A concurrent picker can still read the last complete catalog. A
            # failed refresh never leaves a half-written directory or reports
            # that this copy is the current Project configuration.
            try:
                with TemporaryDirectory(dir=home) as scratch:
                    stage = Path(scratch) / "repository"
                    stage.mkdir()
                    with directory.sftp() as files:
                        reader = _RepositoryReader(files, directory, stage)
                        reader.copy_inputs(key[1], key[2])
                    result = home / reader.digest.hexdigest()
                    if not result.exists():
                        stage.rename(result)
            except OSError, ValueError:
                with self._lock:
                    self._latest.pop(key, None)
                raise
            with self._lock:
                self._latest[key] = result
            return result


class _RepositoryReader:
    def __init__(self, files: SftpClient, directory: SshDirectory, stage: Path) -> None:
        self.files = files
        self.directory = directory
        self.stage = stage
        self.digest = hashlib.sha256(repr(directory).encode())
        self.entries: dict[str, str] = {}
        self.missing: set[str] = set()
        self.size = 0

    def copy_inputs(self, names: Sequence[str], folders: Sequence[str]) -> None:
        from core.projects.sources.markdown import CLAUDE_SETTINGS_FILES

        # Check the configured root even when none of its optional files exist:
        # an offline or missing repository cannot become a clean, empty Project.
        if not stat.S_ISDIR(self.files.stat(self.directory.path).mode):
            raise NotADirectoryError(self.directory.path)
        for source in SOURCE_DEFINITIONS:
            for name in source.paths:
                self._copy(name, tree="." not in PurePosixPath(name).name)
        for name in (*MAIN_INSTRUCTION_FILES, *CLAUDE_SETTINGS_FILES, *names):
            self._copy(name, tree=False)
        for folder in folders:
            self._copy(folder, tree=True)
        for name in _referenced_files(self.stage):
            self._copy(name, tree=False)

    def _copy(self, name: str, *, tree: bool) -> None:
        name = relative_input(name)
        if name in self.missing:
            return
        key = os.path.normcase(name)
        if previous := self.entries.get(key):
            if previous != name:
                raise OSError(f"SSH Project names collide on the vBot server: {previous}, {name}")
            return
        if (
            len(PurePosixPath(name).parts) > 64
            or len(self.entries) + len(self.missing) >= _MAX_ENTRIES
        ):
            raise OSError("SSH Project configuration exceeds its file or nesting limit.")
        remote = self.directory.resolve(name)
        try:
            attributes = self.files.stat(remote, follow_symlinks=False)
        except FileNotFoundError, NotADirectoryError:
            self.missing.add(name)
            return
        # SFTP lstat checks the final component only. Refuse linked parents
        # too, including an instruction Source redirected outside the checkout.
        if self.files.realpath(remote) != remote or stat.S_ISLNK(attributes.mode):
            raise OSError(f"SSH Project configuration uses a linked path: {name}")
        self.entries[key] = name
        local = self.stage / name
        self.digest.update(name.encode() + b"\0")
        if stat.S_ISDIR(attributes.mode):
            self.digest.update(b"D")
            if tree:
                local.mkdir(parents=True, exist_ok=True)
                entries, truncated = self.files.scandir(
                    remote, limit=_MAX_ENTRIES - len(self.entries) - len(self.missing)
                )
                if truncated:
                    raise OSError("SSH Project configuration exceeds its file count limit.")
                for child, _ in sorted(entries, key=lambda item: item[0]):
                    if "/" in child or relative_input(child) != child:
                        raise OSError("The SSH host returned an invalid directory entry.")
                    self._copy(f"{name}/{child}", tree=True)
        elif stat.S_ISREG(attributes.mode):
            if attributes.size > min(_MAX_FILE, _MAX_BYTES - self.size):
                raise OSError(f"SSH Project configuration exceeds the size limit at {name}.")
            data = self.files.read_bytes(remote, limit=min(_MAX_FILE, _MAX_BYTES - self.size))
            self.size += len(data)
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(data)
            self.digest.update(b"F" + hashlib.sha256(data).digest())


def _referenced_files(stage: Path) -> Iterator[str]:
    """Copy repository-relative definitions the two configuration formats reference."""
    from core.projects.sources._reading import json_object
    from core.projects.sources.opencode import CONFIG_FILES

    for name in (".codex/config.toml", *CONFIG_FILES):
        path = stage / name
        if not path.is_file():
            continue
        try:
            if name.endswith(".toml"):
                with path.open("rb") as stream:
                    roles = tomllib.load(stream).get("agents")
                if not isinstance(roles, dict):
                    continue
                references = [
                    role.get("config_file") for role in roles.values() if isinstance(role, dict)
                ]
            else:
                agents = json_object(path).get("agent")
                if not isinstance(agents, dict):
                    continue
                references = [
                    prompt[6:-1]
                    for agent in agents.values()
                    if isinstance(agent, dict)
                    and isinstance(prompt := agent.get("prompt"), str)
                    and prompt.startswith("{file:")
                    and prompt.endswith("}")
                ]
        except ValueError, RecursionError:
            # The format's adapter owns invalid-definition findings.
            continue
        for reference in references:
            if isinstance(reference, str) and reference:
                relative = posixpath.normpath(posixpath.join(posixpath.dirname(name), reference))
                yield relative_input(relative)
