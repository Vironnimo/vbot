"""Which repository instruction files a Project gives its Agents.

Two conventions, both owned here so the System Prompt, the ``project`` Tool,
the Projects view and Chat's folder instructions apply the same names:

- The **main instruction file** is the first existing file of
  :data:`MAIN_INSTRUCTION_FILES` in the repository root. ``AGENTS.md`` is the
  tool-neutral convention; the others are the files Claude Code, Gemini CLI and
  GitHub Copilot read, which usually repeat it, so only one of them loads. The
  choice is made whenever the Working Project frame renders, so a repository
  that gains an ``AGENTS.md`` switches on its own.
- **Folder instructions** are the files of :data:`FOLDER_INSTRUCTION_FILES`
  inside subfolders of the repository. They govern work in their folder and
  below, and Chat hands one to the Agent when it first works there
  (``chat/request-building.md`` -> Folder instructions).
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.computers._sftp import SftpClient
    from core.computers.ssh import SshDirectory

from core.utils.file_status import is_dir_strict, is_file_strict

MAIN_INSTRUCTION_FILES = (
    "AGENTS.md",
    "CLAUDE.md",
    ".claude/CLAUDE.md",
    "GEMINI.md",
    ".github/copilot-instructions.md",
)
FOLDER_INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md")
# Folders of other projects' code or of version control: an instruction file
# there is about developing that package, not about this repository.
_FOREIGN_FOLDERS = frozenset({".git", "node_modules", "site-packages", "__pycache__"})
_CASE_INSENSITIVE = os.name == "nt"


def main_instruction_file(root: Path) -> str | None:
    """Return the repository-relative main instruction file of *root*, or ``None``.

    A name whose status cannot be checked counts as present: it is unavailable,
    never absent, so a file behind a failing check is not silently replaced by
    the next convention. The prompt reader reports the failed read.
    """
    for name in MAIN_INSTRUCTION_FILES:
        if _file_present(root / name):
            return name
    return None


def resolve_instruction_files(
    root: Path, *, automatic: bool, additional: Sequence[str]
) -> list[str]:
    """Return the instruction files a Project loads, in order, each once.

    The main instruction file comes first when *automatic*, then the
    *additional* entries as stored (relative to *root* or absolute). An entry
    naming the same file as an earlier one is dropped.
    """
    main = main_instruction_file(root) if automatic else None
    result: list[str] = []
    seen: set[str] = set()
    for name in [main, *additional] if main is not None else additional:
        key = _identity(root / name)
        if key not in seen:
            seen.add(key)
            result.append(name)
    return result


@dataclass(frozen=True)
class FolderInstructions:
    """Finds the folder instruction files that govern paths inside one repository.

    *root* is the Project's normalized repository path; *loaded* names the
    instruction files the System Prompt already carries, which never count as
    folder instructions.
    """

    root: Path
    loaded: frozenset[str] = frozenset()

    @classmethod
    def for_project(cls, root: Path, loaded: Iterable[str]) -> FolderInstructions:
        return cls(root, frozenset(_identity(root / name) for name in loaded))

    def files_for(self, paths: Sequence[Path], *, seen: Iterable[Path] = ()) -> list[Path]:
        """Return the folder instruction files governing *paths*, outermost first.

        For each absolute path inside the repository, its folder (the path itself
        when it is a directory) and every folder above it up to, but without, the
        repository root contribute their first existing file of
        :data:`FOLDER_INSTRUCTION_FILES`. Paths outside the repository contribute
        nothing, and neither do folders inside a package or version-control folder.
        A file in *seen* or among *paths* is left out: the Agent already has it.
        So is every :data:`MAIN_INSTRUCTION_FILES` location (``.claude/CLAUDE.md``):
        it is a repository-wide file, never the instructions of its folder.
        Blocking: checks the filesystem.
        """
        # Shell working directories can still contain "..". Walk the actual
        # ancestors, not a detour through a sibling (possibly a directory link).
        local_paths = [
            path.resolve() if ".." in path.parts else path for path in paths if path.is_absolute()
        ]
        return _governing_files(
            self.root,
            local_paths,
            self.loaded | {_identity(path) for path in seen},
            key=_identity,
            directory=_directory,
            present=_file_present,
            separator=os.sep,
        )


@dataclass(frozen=True)
class SshFolderInstructions:
    """Find folder instructions under the selected remote repository only."""

    target: SshDirectory
    loaded: tuple[str, ...]

    def key(self, path: PurePosixPath) -> str:
        spelling = path.as_posix()
        return spelling.casefold() if self.target.platform == "windows" else spelling

    def file_id(self, path: PurePosixPath) -> str:
        return f"ssh://{self.target.host}{self.key(path)}"

    def files_for(
        self,
        client: SftpClient,
        paths: Sequence[str],
        *,
        seen: set[str],
    ) -> list[PurePosixPath]:
        root = PurePosixPath(self.target.path)
        prefix = self.key(root).rstrip("/") + "/"

        def directory(path: PurePosixPath) -> bool:
            try:
                return stat.S_ISDIR(client.stat(str(path)).mode)
            except FileNotFoundError, NotADirectoryError, PermissionError:
                return False

        def present(path: PurePosixPath) -> bool:
            try:
                # Automatic Project instruction discovery stays inside the repository.
                canonical = PurePosixPath(client.realpath(str(path)))
                return self.key(canonical).startswith(prefix) and stat.S_ISREG(
                    client.stat(str(canonical)).mode
                )
            except PermissionError:
                return True
            except FileNotFoundError, NotADirectoryError:
                return False

        canonical_paths: list[PurePosixPath] = []
        for spelling in dict.fromkeys(paths):
            try:
                resolved = PurePosixPath(client.realpath(spelling))
            except FileNotFoundError, NotADirectoryError:
                # A successful deletion still worked in its surviving parent.
                try:
                    resolved = PurePosixPath(client.realpath(str(PurePosixPath(spelling).parent)))
                except FileNotFoundError, NotADirectoryError, PermissionError:
                    continue
            except PermissionError:
                continue
            if self.key(resolved).startswith(prefix):
                canonical_paths.append(resolved)
        return [
            path
            for path in _governing_files(
                root,
                canonical_paths,
                {self.key(root / name) for name in self.loaded},
                key=self.key,
                directory=directory,
                present=present,
                separator="/",
            )
            if self.file_id(path) not in seen
        ]


def _governing_files[P: PurePath](
    root: P,
    paths: Sequence[P],
    excluded: set[str] | frozenset[str],
    *,
    key: Callable[[P], str],
    directory: Callable[[P], bool],
    present: Callable[[P], bool],
    separator: str,
) -> list[P]:
    root_key = key(root)
    prefix = root_key.rstrip(separator) + separator
    main_locations = {key(root / name) for name in MAIN_INSTRUCTION_FILES}
    known = set(excluded) | {key(path) for path in paths}
    checked: set[str] = set()
    found: list[P] = []
    for path in paths:
        folders: list[P] = []
        folder = path if directory(path) else path.parent
        while (identity := key(folder)) != root_key and identity.startswith(prefix):
            if identity in checked:
                break
            checked.add(identity)
            folders.append(folder)
            folder = folder.parent
        for folder in reversed(folders):
            if not _FOREIGN_FOLDERS.isdisjoint(key(folder)[len(prefix) :].split(separator)):
                break
            for name in FOLDER_INSTRUCTION_FILES:
                candidate = folder / name
                identity = key(candidate)
                if identity not in main_locations and present(candidate):
                    if identity not in known:
                        known.add(identity)
                        found.append(candidate)
                    break
    return found


def _file_present(path: Path) -> bool:
    try:
        return is_file_strict(path)
    except OSError:
        return True


def _directory(path: Path) -> bool:
    try:
        return is_dir_strict(path)
    except OSError:
        return False


def _identity(path: Path) -> str:
    """The comparison key of an absolute path: case-folded on Windows only."""
    text = os.path.normpath(path)
    return text.casefold() if _CASE_INSENSITIVE else text
