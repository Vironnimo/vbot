"""Read-only local inputs for the Project's existing repository parsers.

Working files always stay on the SSH host. Source and Skill readers need real
paths that outlive the scan (selected Profiles and Skill registries keep them),
so immutable, content-addressed snapshots are leased by their readers.
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import stat
import tomllib
from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from threading import Lock
from typing import TYPE_CHECKING, NamedTuple
from weakref import WeakValueDictionary

from core.projects._source_cache import Snapshot, SnapshotPath, SnapshotWorkspace
from core.projects.instructions import MAIN_INSTRUCTION_FILES
from core.projects.sources.catalog import SOURCE_DEFINITIONS, folder_source_path
from core.utils.ids import is_reserved_name
from core.utils.ssh_authority import require_ssh_work, ssh_work_scope

if TYPE_CHECKING:
    from core.computers._sftp import SftpClient
    from core.computers.ssh import SshDirectory
    from core.projects.projects import Project
    from core.projects.sources.profile import SourceSelection

_MAX_CACHED = 16
_MAX_ENTRIES = 4096
_MAX_FILE = 4 * 1024 * 1024
_MAX_BYTES = 32 * 1024 * 1024

type _SourceKey = tuple[SshDirectory, tuple[str, ...], tuple[str, ...]]


class _SourceRead(NamedTuple):
    project: Project | None
    snapshot: Snapshot


type SshSourceReads = dict[tuple[SshProjectSources, _SourceKey], _SourceRead]

_resolution_snapshots: ContextVar[SshSourceReads | None] = ContextVar(
    "ssh_source_resolution_snapshots", default=None
)


@contextmanager
def ssh_source_resolution(snapshots: SshSourceReads | None = None) -> Iterator[None]:
    """Share fresh configuration reads within an operation and its dependent reads."""
    if snapshots is None and _resolution_snapshots.get() is not None:
        yield
        return
    token = _resolution_snapshots.set(snapshots if snapshots is not None else {})
    try:
        yield
    finally:
        _resolution_snapshots.reset(token)


def with_source_access[R, **P](
    allowed: bool | SshDirectory, function: Callable[P, R], /, *args: P.args, **kwargs: P.kwargs
) -> R:
    """Limit nested synchronous reads inside the worker that resolves a Project."""
    with ssh_work_scope(allowed):
        return function(*args, **kwargs)


def require_source_access(directory: SshDirectory | None) -> None:
    try:
        require_ssh_work(directory)
    except PermissionError as error:
        from core.projects.projects import SshProjectAccessError

        if directory is None:
            raise SshProjectAccessError(
                "This input is bound to an SSH directory and cannot use a local Project."
            ) from error
        raise SshProjectAccessError("This request cannot use an SSH Project.") from error


def relative_input(value: object, *, portable: bool = True) -> str:
    if not isinstance(value, str) or not value or "\0" in value or (portable and "\\" in value):
        raise ValueError("SSH Project inputs require a repository-relative path using '/'.")
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or not path.parts
        or path.parts[0].startswith("~")
        or any(part == ".." or (portable and is_reserved_name(part)) for part in path.parts)
    ):
        raise ValueError(f"Invalid SSH Project input path: {value!r}")
    return path.as_posix()


def relative_reference(config: str, reference: str, *, windows_target: bool) -> str:
    """Use the same remote spelling when staging a reference and when a parser opens it."""
    if windows_target:
        reference = reference.replace("\\", "/")
    if reference.startswith("~"):
        raise ValueError("SSH Project references must be relative to the repository.")
    relative = posixpath.normpath(posixpath.join(posixpath.dirname(config), reference))
    return relative_input(relative, portable=os.name == "nt" or windows_target)


async def ssh_rule_sources_changed(paths: Sequence[Path]) -> bool:
    """Check each SSH repository supplying the Agent's rules once at the decision boundary."""
    from core.projects._resolution_context import _SSH_REPOSITORY_WORKERS

    selections: dict[Snapshot, set[str]] = {}
    for path in paths:
        if isinstance(path, SnapshotPath) and (snapshot := path.snapshot) is not None:
            relative = path.relative_to(snapshot.path()).as_posix()
            selections.setdefault(snapshot, set()).add(relative)
    for snapshot, names in selections.items():
        if await _SSH_REPOSITORY_WORKERS.for_owner(snapshot.ssh_host).run(
            snapshot.rule_sources_changed, names
        ):
            return True
    return False


class SshProjectSources:
    """Caches the current read-only repository inputs separately from Project identity."""

    def __init__(self, parent: Path) -> None:
        self._parent = parent.resolve()
        self._workspace: SnapshotWorkspace | None = None
        self._latest: OrderedDict[_SourceKey, Snapshot] = OrderedDict()
        self._versions: WeakValueDictionary[str, Snapshot] = WeakValueDictionary()
        self._writers: WeakValueDictionary[_SourceKey, Lock] = WeakValueDictionary()
        self._lock = Lock()
        self._closed = False

    def close(self) -> None:
        with self._lock:
            self._closed = True
            previous, self._latest = self._latest, OrderedDict()
            workspace, self._workspace = self._workspace, None
        # Dropping the final lease may unlink many files.
        previous.clear()
        del workspace

    def source_path(self, directory: SshDirectory, file: Path) -> str:
        """Map parser paths from the current or a still leased previous snapshot."""
        if isinstance(file, SnapshotPath) and file.snapshot is not None:
            root = Path(file.snapshot.temporary.name) / "repository"
        else:
            with self._lock:
                if self._workspace is None:
                    raise ValueError("The SSH Project source snapshot is unavailable.")
                workspace = self._workspace.root
            version, subdir, *_ = file.resolve().relative_to(workspace).parts
            if subdir != "repository":
                raise ValueError("Invalid SSH Project source path.")
            root = workspace / version / subdir
        return directory.resolve(file.resolve().relative_to(root).as_posix())

    def cached(
        self,
        directory: SshDirectory,
        additional: Sequence[str],
        selections: Sequence[SourceSelection],
    ) -> Path | None:
        require_source_access(directory)
        key = self._key(directory, additional, selections)
        with self._lock:
            if snapshot := self._latest.get(key):
                self._latest.move_to_end(key)
                return snapshot.path()
            return None

    @staticmethod
    def _key(
        directory: SshDirectory, additional: Sequence[str], selections: Sequence[SourceSelection]
    ) -> _SourceKey:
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
        project: Project | None = None,
    ) -> Path:
        require_source_access(directory)
        if not refresh and (current := self.cached(directory, additional, selections)) is not None:
            return current
        key = self._key(directory, additional, selections)
        scoped = _resolution_snapshots.get()
        with self._lock:
            if self._closed:
                raise OSError("The SSH Project store has closed.")
            if (
                scoped is not None
                and (read := scoped.get((self, key))) is not None
                and read.project == project
                and read.snapshot is self._latest.get(key)
            ):
                return read.snapshot.path()
            if self._workspace is None:
                self._workspace = SnapshotWorkspace(self._parent)
            workspace = self._workspace
            writer = self._writers.setdefault(key, Lock())
        with writer:
            with self._lock:
                if self._closed:
                    raise OSError("The SSH Project store has closed.")
            if (
                not refresh
                and (current := self.cached(directory, additional, selections)) is not None
            ):
                return current
            # Downloads of different Projects do not block each other or close().
            temporary = TemporaryDirectory(dir=workspace.root)
            stage = Path(temporary.name) / "repository"
            try:
                stage.mkdir()
                with directory.sftp() as files:
                    reader = _RepositoryReader(files, directory, stage)
                    rule_sources_changed = reader.copy_inputs(key[1], key[2])
                version = reader.digest.hexdigest()
                with self._lock:
                    if self._closed:
                        raise OSError("The SSH Project store has closed.")
                    snapshot = self._versions.get(version)
                    if snapshot is None:
                        snapshot = Snapshot(
                            workspace,
                            temporary,
                            ssh_host=directory.host,
                            windows_target=directory.platform == "windows",
                            folder_aliases=reader.folder_aliases,
                            rule_sources_changed=rule_sources_changed,
                        )
                        self._versions[version] = snapshot
                    self._latest[key] = snapshot
                    self._latest.move_to_end(key)
                    if len(self._latest) > _MAX_CACHED:
                        self._latest.popitem(last=False)
                    if scoped is not None:
                        scoped[self, key] = _SourceRead(project, snapshot)
                    result = snapshot.path()
            except BaseException:
                temporary.cleanup()
                with self._lock:
                    self._latest.pop(key, None)
                raise
            if snapshot.temporary is not temporary:
                temporary.cleanup()
            return result


class _RepositoryReader:
    def __init__(self, files: SftpClient, directory: SshDirectory, stage: Path | None) -> None:
        self.files = files
        self.directory = directory
        self.stage = stage
        self.digest = hashlib.sha256(repr(directory).encode())
        self.entries: dict[str, str] = {}
        self.folder_aliases: dict[str, str] = {}
        self.fingerprints: dict[str, bytes] = {}
        self.missing: set[str] = set()
        self.size = 0
        self.canonical_root = self.files.realpath(directory.path).rstrip("/") or "/"
        self.windows_names = os.name == "nt" or directory.platform == "windows"

    def copy_inputs(
        self, names: Sequence[str], folders: Sequence[str]
    ) -> Callable[[set[str]], bool]:
        from core.projects.sources.markdown import CLAUDE_SETTINGS_FILES

        # Check the configured root even when none of its optional files exist:
        # an offline or missing repository cannot become a clean, empty Project.
        if not stat.S_ISDIR(self.files.stat(self.directory.path).mode):
            raise NotADirectoryError(self.directory.path)
        # The first request for a path decides whether to walk it. A file
        # selection that names a Skill folder must not suppress that tree.
        for folder in folders:
            self._copy(folder, tree=True)
        for source in SOURCE_DEFINITIONS:
            for name in source.paths:
                self._copy(name, tree="." not in PurePosixPath(name).name)
        for name in (*MAIN_INSTRUCTION_FILES, *CLAUDE_SETTINGS_FILES, *names):
            self._copy(name, tree=False)
        assert self.stage is not None
        references = tuple(
            _referenced_files(self.stage, windows_target=self.directory.platform == "windows")
        )
        for _, name in references:
            self._copy(name, tree=False)
        return partial(_rule_sources_changed, self.directory, self.fingerprints, references)

    def _copy(self, name: str, *, tree: bool, ancestors: tuple[str, ...] = ()) -> None:
        if name in self.missing:
            return
        key = os.path.normcase(name)
        if previous := self.entries.get(key):
            if previous != name and self.directory.platform != "windows":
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
        # Materialize only targets inside this repository; never reproduce a link
        # in the server snapshot. The canonical path also detects directory loops.
        try:
            canonical = self.files.realpath(remote)
            normalized = posixpath.normpath(canonical)
            root = self.canonical_root
            if self.directory.platform == "windows":
                normalized, root = normalized.casefold(), root.casefold()
            if normalized != root and not normalized.startswith(root.rstrip("/") + "/"):
                return
            if normalized in ancestors or normalized == root:
                return
            if stat.S_ISLNK(attributes.mode):
                requested = posixpath.normpath(remote)
                if normalized == (
                    requested.casefold() if self.directory.platform == "windows" else requested
                ):
                    return
                attributes = self.files.stat(canonical)
        except FileNotFoundError, NotADirectoryError:
            return
        self.entries[key] = name
        local = self.stage / name if self.stage is not None else None
        self.digest.update(name.encode() + b"\0")
        if stat.S_ISDIR(attributes.mode):
            self.digest.update(b"D")
            # Materialization replaces links with directories. Preserve the
            # remote identity for deduplication, even when the bytes match a
            # previously independent folder in a cached snapshot.
            key = name.casefold() if self.directory.platform == "windows" else name
            target = posixpath.relpath(normalized, root)
            if target != key:
                self.folder_aliases[key] = target
                self.digest.update(b"\0" + target.encode() + b"\0")
            self.fingerprints[name] = b"D"
            if tree:
                if local is not None:
                    local.mkdir(parents=True, exist_ok=True)
                entries, truncated = self.files.scandir(
                    canonical, limit=_MAX_ENTRIES - len(self.entries) - len(self.missing)
                )
                if truncated:
                    raise OSError("SSH Project configuration exceeds its file count limit.")
                for child, _ in sorted(entries, key=lambda item: item[0]):
                    # SFTP supplies a single basename. Preserve existing POSIX
                    # names unless a Windows path would alias or reject them.
                    child_name = f"{name}/{child}"
                    if self.windows_names and is_reserved_name(child):
                        self.missing.add(child_name)
                        continue
                    self._copy(child_name, tree=True, ancestors=(*ancestors, normalized))
        elif stat.S_ISREG(attributes.mode):
            if attributes.size > min(_MAX_FILE, _MAX_BYTES - self.size):
                raise OSError(f"SSH Project configuration exceeds the size limit at {name}.")
            data = self.files.read_bytes(canonical, limit=min(_MAX_FILE, _MAX_BYTES - self.size))
            self.size += len(data)
            if local is not None:
                local.parent.mkdir(parents=True, exist_ok=True)
                local.write_bytes(data)
            content = b"F" + hashlib.sha256(data).digest()
            self.digest.update(content)
            self.fingerprints[name] = content


def _rule_sources_changed(
    directory: SshDirectory,
    fingerprints: dict[str, bytes],
    references: tuple[tuple[str, str], ...],
    names: set[str],
) -> bool:
    """Check only the selected Agent's files and the folders where it could be replaced."""
    require_source_access(directory)
    names = {
        relative_input(name, portable=os.name == "nt" or directory.platform == "windows")
        for name in names
    }
    folders = {
        name
        for source in SOURCE_DEFINITIONS
        if source.kind == "agents"
        for name in source.paths
        if name in names and "." not in PurePosixPath(name).name
    }
    selected = names.union(target for config, target in references if config in names)
    prefixes = tuple(folder + "/" for folder in folders)
    expected = {
        path: value
        for path, value in fingerprints.items()
        if path in selected or path.startswith(prefixes)
    }
    with directory.sftp() as files:
        reader = _RepositoryReader(files, directory, None)
        if not stat.S_ISDIR(files.stat(directory.path).mode):
            raise NotADirectoryError(directory.path)
        for name in sorted(selected):
            reader._copy(name, tree=name in folders)
        return reader.fingerprints != expected


def _referenced_files(stage: Path, *, windows_target: bool) -> Iterator[tuple[str, str]]:
    """Copy repository-relative definitions the two configuration formats reference."""
    from core.projects.sources._reading import json_object, read_text
    from core.projects.sources.opencode import CONFIG_FILES

    for name in (".codex/config.toml", *CONFIG_FILES):
        path = stage / name
        if not path.is_file():
            continue
        try:
            if name.endswith(".toml"):
                roles = tomllib.loads(read_text(path)).get("agents")
                if not isinstance(roles, dict):
                    continue
                references = [
                    value.strip()
                    for role in roles.values()
                    if isinstance(role, dict) and isinstance(value := role.get("config_file"), str)
                ]
            else:
                agents = json_object(path).get("agent")
                if not isinstance(agents, dict):
                    continue
                references = [
                    prompt[6:-1]
                    for agent in agents.values()
                    if isinstance(agent, dict)
                    and isinstance(value := agent.get("prompt"), str)
                    and (prompt := value.strip()).startswith("{file:")
                    and prompt.endswith("}")
                ]
        except ValueError, RecursionError:
            # The format's adapter owns invalid-definition findings.
            continue
        for reference in references:
            if reference:
                try:
                    # References have their own adapters and findings. A malformed
                    # optional definition cannot veto the rest of the Project.
                    yield name, relative_reference(name, reference, windows_target=windows_target)
                except ValueError:
                    continue
