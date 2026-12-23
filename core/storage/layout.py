"""Canonical vBot data-directory paths and non-destructive initialization."""

from __future__ import annotations

import argparse
import errno
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

if __package__:
    from core.utils.file_status import is_dir_strict
else:
    # Setup can load this file without importing the checkout's core package.
    import runpy

    is_dir_strict = runpy.run_path(str(Path(__file__).parents[1] / "utils" / "file_status.py"))[
        "is_dir_strict"
    ]

DATA_DIRECTORY_RELATIVE_PATHS = (
    Path("artifacts"),
    Path("artifacts/attachments"),
    Path("artifacts/speech"),
    Path("artifacts/models"),
    Path("artifacts/debug"),
    Path("artifacts/performance"),
    Path("artifacts/temp"),
    Path("artifacts/temp/atomic"),
    Path("artifacts/temp/commands"),
    Path("artifacts/temp/providers"),
    Path("artifacts/temp/scratch"),
    Path("artifacts/temp/subagents"),
    Path("artifacts/temp/terminals"),
    Path("artifacts/temp/web_fetch"),
    Path("statistics"),
    Path("agents"),
    Path("archive"),
    Path("bootstrap"),
    Path("calendar"),
    Path("channels"),
    Path("cron"),
    Path("extensions"),
    Path("logs"),
    Path("processes"),
    Path("projects"),
    Path("prompts"),
    Path("recall"),
    Path("skills"),
    Path("terminals"),
)

SETTINGS_FILE_NAME = "settings.json"
# An empty Settings document in the current Settings format. Kept literal so this
# module stays importable without the Settings domain (setup runs it as a script);
# a test pins it to ``core.settings.SETTINGS_FORMAT``.
INITIAL_SETTINGS_DOCUMENT = '{\n  "format_version": 1\n}\n'


@dataclass(frozen=True, slots=True)
class DataDirectoryLayout:
    """Immutable named paths rooted at one vBot data directory."""

    root: Path

    def __init__(self, root: str | Path) -> None:
        object.__setattr__(self, "root", Path(root).expanduser())

    @property
    def artifacts(self) -> Path:
        return self.root / "artifacts"

    @property
    def attachments(self) -> Path:
        return self.artifacts / "attachments"

    @property
    def session_attachments(self) -> Path:
        return self.artifacts / "session-attachments"

    @property
    def prepared_images(self) -> Path:
        """Disposable prepared attachment images, created on demand."""
        return self.artifacts / "prepared-images"

    @property
    def speech(self) -> Path:
        return self.artifacts / "speech"

    @property
    def speech_engines(self) -> Path:
        return self.root / "speech-engines"

    @property
    def embedding_engines(self) -> Path:
        return self.root / "embedding-engines"

    @property
    def models(self) -> Path:
        return self.artifacts / "models"

    @property
    def debug(self) -> Path:
        return self.artifacts / "debug"

    @property
    def performance(self) -> Path:
        return self.artifacts / "performance"

    @property
    def skill_documentation(self) -> Path:
        """Disposable composed vbot-docs generations, owned by Skills."""
        return self.artifacts / "skill-docs"

    @property
    def temporary(self) -> Path:
        return self.artifacts / "temp"

    @property
    def atomic_temporary(self) -> Path:
        return self.temporary / "atomic"

    @property
    def command_temporary(self) -> Path:
        return self.temporary / "commands"

    @property
    def scratch_temporary(self) -> Path:
        return self.temporary / "scratch"

    @property
    def scratch_state_temporary(self) -> Path:
        """Disposable Scratch bookkeeping, created and repaired by its owner."""
        return self.temporary / "scratch-state"

    @property
    def subagent_temporary(self) -> Path:
        return self.temporary / "subagents"

    @property
    def terminal_temporary(self) -> Path:
        return self.temporary / "terminals"

    @property
    def statistics(self) -> Path:
        return self.root / "statistics"

    @property
    def agents(self) -> Path:
        return self.root / "agents"

    @property
    def archive(self) -> Path:
        return self.root / "archive"

    @property
    def channels(self) -> Path:
        return self.root / "channels"

    @property
    def bootstrap(self) -> Path:
        return self.root / "bootstrap"

    @property
    def calendar(self) -> Path:
        return self.root / "calendar"

    @property
    def cron(self) -> Path:
        return self.root / "cron"

    @property
    def extensions(self) -> Path:
        return self.root / "extensions"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def instance_command(self) -> Path:
        """The ``vbot`` command a server from a source checkout gives its shells."""
        return self.root / "bin"

    @property
    def processes(self) -> Path:
        return self.root / "processes"

    @property
    def projects(self) -> Path:
        return self.root / "projects"

    @property
    def prompts(self) -> Path:
        return self.root / "prompts"

    @property
    def recall(self) -> Path:
        return self.root / "recall"

    @property
    def skills(self) -> Path:
        return self.root / "skills"

    @property
    def terminals(self) -> Path:
        return self.root / "terminals"

    @property
    def settings_file(self) -> Path:
        return self.root / SETTINGS_FILE_NAME

    @property
    def sessions_db_path(self) -> Path:
        """Canonical SQLite file for persisted Sessions."""
        return self.root / "sessions.db"

    @property
    def data_store_marker_path(self) -> Path:
        """Current-format marker authorizing the canonical SQLite databases."""
        return self.root / "data-store.json"

    @property
    def directories(self) -> tuple[Path, ...]:
        return tuple(self.root / relative_path for relative_path in DATA_DIRECTORY_RELATIVE_PATHS)


def _write_bootstrap_marker_fallback(data_dir: Path) -> None:
    """Fallback bootstrap marker writer for ``python core/storage/layout.py``.

    The canonical writer lives in :mod:`core.database.marker` and is imported
    at call time. When the storage layout is executed as a standalone script
    (``python core/storage/layout.py``) the ``core`` package is not on
    ``sys.path`` and that import fails. This fallback writes the same JSON
    shape directly (an empty database list authorizes creating every
    canonical database) so manual invocations still produce a current-format
    data directory without requiring ``PYTHONPATH``.
    """

    import json as _json
    import os as _os
    import uuid as _uuid

    payload = {"format_version": 1, "databases": {}}
    target = Path(data_dir) / "data-store.json"
    text = _json.dumps(payload, indent=2, sort_keys=True) + "\n"
    tmp = target.with_name(f".{target.name}.{_uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            _os.fsync(handle.fileno())
        _os.replace(tmp, target)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    if _os.name == "posix":
        try:
            fd = _os.open(target.parent, _os.O_RDONLY | getattr(_os, "O_DIRECTORY", 0))
            try:
                _os.fsync(fd)
            finally:
                _os.close(fd)
        except OSError:
            pass


def _create_directory(path: Path, *, descend: bool) -> bool:
    """Create *path* and report whether this call created it.

    Returns ``False`` when the path already exists, including when a
    concurrent initializer created it between the existence check and
    ``mkdir``. Never create children through a link below the configured root.
    """

    if is_dir_strict(path, follow_symlinks=not descend):
        return False
    try:
        path.mkdir()
    except FileExistsError:
        if is_dir_strict(path, follow_symlinks=not descend):
            return False
        raise NotADirectoryError(f"Invalid canonical data-directory path: {path}") from None
    return True


def _publish_noreplace(staging: Path, target: Path) -> None:
    """Publish a prepared path atomically, never replacing an existing entry."""
    if sys.platform == "win32":
        # Windows rename fails if the destination exists.
        staging.rename(target)
        return
    if sys.platform != "linux":
        raise OSError(errno.ENOTSUP, "Atomic data-directory creation is unsupported", str(target))

    import ctypes

    # POSIX rename replaces an empty directory. Linux's no-replace form is
    # essential here: an existing unmarked root must never be adopted.
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        rename = libc.renameat2
    except AttributeError as exc:
        raise OSError(errno.ENOTSUP, "Atomic data-directory creation is unsupported") from exc
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(staging), -100, os.fsencode(target), 1) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(target))
    descriptor = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _create_marked_root(root: Path, settings: str) -> bool:
    """A new root becomes visible only once its authorization marker is complete."""
    try:
        root.stat()
    except FileNotFoundError:
        pass
    else:
        return False

    root.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=f".{root.name}.initializing-", dir=root.parent) as temporary:
        staging = Path(temporary)
        _write_initial_settings(staging / SETTINGS_FILE_NAME, settings)
        # Import at call time: storage is at the bottom of the import graph.
        # The fallback also supports executing layout.py as a standalone script.
        try:
            from core.database.marker import write_bootstrap_marker
        except ImportError:
            _write_bootstrap_marker_fallback(staging)
        else:
            write_bootstrap_marker(staging)
        try:
            _publish_noreplace(staging, root)
        except FileExistsError:
            return False
    return True


def _write_initial_settings(path: Path, document: str = INITIAL_SETTINGS_DOCUMENT) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as settings:
        settings.write(document)
        settings.flush()
        os.fsync(settings.fileno())


def _seed_missing_settings(path: Path) -> bool:
    """Publish complete initial Settings unless another entry already owns the name."""
    try:
        path.lstat()
    except FileNotFoundError:
        pass
    else:
        return False
    with TemporaryDirectory(prefix=".settings.initializing-", dir=path.parent) as temporary:
        staging = Path(temporary) / path.name
        _write_initial_settings(staging)
        try:
            _publish_noreplace(staging, path)
        except FileExistsError:
            return False
    return True


@dataclass(frozen=True, slots=True)
class DataDirectoryInitializationResult:
    """Paths created by one non-destructive initialization call."""

    layout: DataDirectoryLayout
    created_directories: tuple[Path, ...]
    created_files: tuple[Path, ...]
    unavailable_directories: tuple[Path, ...] = ()


def initialize_data_directory(
    data_dir: str | Path,
    *,
    require_new: bool = False,
    new_root_settings: str = INITIAL_SETTINGS_DOCUMENT,
    allow_unavailable_directories: bool = False,
) -> DataDirectoryInitializationResult:
    """Create the canonical layout, optionally requiring exclusive root creation.

    ``new_root_settings`` is the complete Settings JSON for a new root only.
    Credentials are never seeded: they live in the Secret Store
    (``secrets.json``), which its first write creates.

    At runtime, an unavailable subdirectory can be reported to the caller
    while the other owners' directories and the root Settings are prepared.
    """

    layout = DataDirectoryLayout(data_dir)
    created_directories: list[Path] = []
    created_files: list[Path] = []
    unavailable_directories: list[Path] = []
    if _create_marked_root(layout.root, new_root_settings):
        created_directories.append(layout.root)
        created_files.extend((layout.data_store_marker_path, layout.settings_file))
    elif require_new:
        raise FileExistsError(f"Data-directory path already exists: {layout.root}")
    elif not layout.root.is_dir():
        raise NotADirectoryError(f"Data-directory path is not a directory: {layout.root}")

    directories = layout.directories
    parents = {path.parent for path in directories}
    for directory in directories:
        if directory.parent in unavailable_directories:
            unavailable_directories.append(directory)
            continue
        try:
            if _create_directory(directory, descend=directory in parents):
                created_directories.append(directory)
        except OSError:
            if not allow_unavailable_directories:
                raise
            unavailable_directories.append(directory)
    if layout.settings_file not in created_files and _seed_missing_settings(layout.settings_file):
        created_files.append(layout.settings_file)

    return DataDirectoryInitializationResult(
        layout=layout,
        created_directories=tuple(created_directories),
        created_files=tuple(created_files),
        unavailable_directories=tuple(unavailable_directories),
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Create the canonical vBot data-directory layout without overwriting files."
    )
    parser.add_argument("data_dir", type=Path, help="vBot data directory to initialize")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        result = initialize_data_directory(args.data_dir)
    except OSError as error:
        print(f"data-directory-layout..... ERROR: {error}", file=sys.stderr)
        return 1

    print(f"data-directory-layout..... initialized={result.layout.root}")
    print(
        "data-directory-layout..... "
        f"created_directories={len(result.created_directories)} "
        f"created_files={len(result.created_files)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
