"""Read-only source discovery shared by the product importer and reading Skill."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from typing import Any

from core.external_history.databases import list_database, read_database
from core.external_history.errors import ExternalHistoryError
from core.external_history.files import read_session, read_source_bytes
from core.external_history.records import SOURCES, ExternalSession
from core.utils.file_status import is_dir_strict, is_file_strict, is_link_status, stat_or_none

_DATABASE_SUFFIXES = {".db", ".sqlite"}
_SOURCE_READ_ERRORS = (
    OSError,
    sqlite3.Error,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    RecursionError,
)
_OPENCLAW_DATABASE = "openclaw-agent.sqlite"


@dataclass(frozen=True)
class ExternalMemory:
    """A single read of a UTF-8 document, before preview normalization."""

    source: str
    path: Path
    original: bytes = field(repr=False)
    content: str = field(init=False, repr=False)
    digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "content", self.original.decode("utf-8"))
        object.__setattr__(self, "digest", hashlib.sha256(self.original).hexdigest())


def _claude_provider_cache(project: Path, problems: list[str] | None = None) -> bool:
    # Claude Code also writes temporary copies of vBot Sessions in projects/.
    # A similar project name alone must never hide someone's own history.
    if not re.search(r"-vbot-[0-9a-f]{32}\Z", os.path.normcase(project.name)):
        return False
    marker = project / ".vbot-lease"
    try:
        return is_file_strict(marker, follow_symlinks=False)
    except OSError as exc:
        if problems is None:
            raise ExternalHistoryError(
                f"Cannot check the selected Claude Code project: {exc}."
            ) from exc
        problems.append(f"{marker.as_posix()}: {exc}")
        return True


def source_root(source: str, path: str | None) -> Path:
    if source not in SOURCES:
        raise ExternalHistoryError("Unknown source. Choose " + ", ".join(SOURCES) + ".")
    if path:
        root = Path(path).expanduser().absolute()
        if source == "claude-code":
            try:
                resolved = root.resolve()
            except OSError as exc:
                raise ExternalHistoryError(
                    f"Cannot resolve the selected Claude Code path: {exc}."
                ) from exc
            if any(
                os.path.normcase(folder.parent.name) == "projects"
                and _claude_provider_cache(folder)
                for folder in (resolved, *resolved.parents)
            ):
                raise ExternalHistoryError("Select an external Claude Code project or export.")
        return root
    defaults = {
        "codex": ("CODEX_HOME", Path.home() / ".codex"),
        "claude-code": ("CLAUDE_CONFIG_DIR", Path.home() / ".claude"),
        "hermes": ("HERMES_HOME", Path.home() / ".hermes"),
        "openclaw": ("OPENCLAW_STATE_DIR", Path.home() / ".openclaw"),
        "opencode": (
            "OPENCODE_DB",
            Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))) / "opencode",
        ),
    }
    variable, default = defaults[source]
    return Path(os.environ.get(variable) or default).expanduser().absolute()


def _walk(
    root: Path,
    suffixes: set[str],
    problems: list[str],
    *,
    claude_projects: bool = False,
    openclaw_agents: bool = False,
) -> list[Path]:
    def on_error(error: OSError) -> None:
        if not isinstance(error, (FileNotFoundError, NotADirectoryError)):
            path = Path(error.filename) if error.filename else root
            problems.append(f"{path.as_posix()}: {error}")

    found = []
    for current, directories, files in os.walk(root, onerror=on_error, followlinks=False):
        directory = Path(current)
        directories[:] = [
            name
            for name in directories
            # A plugin cache may itself have a sessions/ or transcripts/ tree.
            # Direct children of agents/ are Agent ids, including "plugins".
            if not (openclaw_agents and directory != root and os.path.normcase(name) == "plugins")
            and stat.S_ISDIR(_entry_mode(directory / name, problems))
            and not (
                claude_projects
                and directory == root
                and _claude_provider_cache(directory / name, problems)
            )
        ]
        for name in files:
            path = directory / name
            if path.suffix.lower() in suffixes and stat.S_ISREG(_entry_mode(path, problems)):
                found.append(path)
    return found


def _entry_mode(path: Path, problems: list[str], *, follow_symlinks: bool = False) -> int:
    try:
        status = stat_or_none(path, follow_symlinks=follow_symlinks)
    except OSError as exc:
        problems.append(f"{path.as_posix()}: {exc}")
        return 0
    return (
        status.st_mode
        if status is not None and (follow_symlinks or not is_link_status(status))
        else 0
    )


def _existing_trees(root: Path, names: tuple[str, ...], problems: list[str]) -> list[Path]:
    return [
        root / name
        for name in names
        if stat.S_ISDIR(_entry_mode(root / name, problems, follow_symlinks=True))
    ]


def _transcripts(source: str, root: Path, problems: list[str]) -> list[Path]:
    if is_file_strict(root):
        return [root]
    if not is_dir_strict(root):
        raise ExternalHistoryError(
            f"Source not found: {root.as_posix()}. Pass --path with its data directory or "
            f"an exported file."
        )
    trees = {
        "codex": ("sessions", "archived_sessions"),
        "claude-code": ("projects",),
        "openclaw": ("agents",),
        "hermes": (),
        "opencode": (),
    }[source]
    selected: list[Path] = []
    for tree in _existing_trees(root, trees, problems):
        for file in _walk(
            tree,
            {".jsonl", ".sqlite"},
            problems,
            claude_projects=source == "claude-code",
            openclaw_agents=source == "openclaw",
        ):
            if (
                source != "openclaw"
                or file.name.lower() == _OPENCLAW_DATABASE
                or any(
                    os.path.normcase(name) in {"sessions", "transcripts"}
                    for name in file.parent.relative_to(tree).parts
                )
            ):
                selected.append(file)
    # App homes contain plugins, credentials and caches. Never recursively scan
    # them as an untyped export directory. Explicit nested export folders work.
    for item in root.iterdir():
        name = item.name.lower()
        if (
            source == "hermes"
            and name == "state.db"
            or source == "openclaw"
            and name == _OPENCLAW_DATABASE
            or source == "opencode"
            and name.startswith("opencode")
            and item.suffix.lower() == ".db"
            or item.suffix.lower() in {".jsonl", ".json"}
            and name
            not in {
                "settings.json",
                "config.json",
                "auth.json",
                "history.jsonl",
                "sessions.json",
                "package.json",
                "package-lock.json",
            }
        ) and stat.S_ISREG(_entry_mode(item, problems)):
            selected.append(item)
    return sorted(set(selected))


def _scan_sessions(source: str, root: Path) -> tuple[list[dict[str, Any]], list[str]]:
    rows: list[dict[str, Any]] = []
    problems: list[str] = []
    for candidate in _transcripts(source, root, problems):
        try:
            if candidate.suffix.lower() in _DATABASE_SUFFIXES:
                rows.extend(list_database(source, candidate, problems))
            else:
                rows.append(read_session(source, candidate).summary())
        except (ExternalHistoryError, *_SOURCE_READ_ERRORS) as exc:
            problems.append(f"{candidate.as_posix()}: {exc}")
    return rows, problems


def _memory_files(source: str, root: Path, problems: list[str]) -> list[Path]:
    if is_file_strict(root):
        if root.suffix.lower() != ".md":
            raise ExternalHistoryError("Choose a Markdown Memory file.")
        return [root]
    if not is_dir_strict(root):
        raise ExternalHistoryError(
            f"Source not found: {root.as_posix()}. Pass --path with an existing Memory "
            f"file or directory."
        )
    names = ("memory", "memories", "memories_v2", "agent-memory", "agent-memory-local")
    roots = _existing_trees(root, names, problems)
    files: list[Path] = []
    root_entries = list(root.iterdir())
    if root.name in names:
        roots.append(root)
    if source == "claude-code":
        projects = root / "projects"
        if stat.S_ISDIR(_entry_mode(projects, problems, follow_symlinks=True)):
            try:
                project_entries = list(projects.iterdir())
            except FileNotFoundError, NotADirectoryError:
                project_entries = []
            except OSError as exc:
                problems.append(f"{projects.as_posix()}: {exc}")
                project_entries = []
            for project in project_entries:
                if stat.S_ISDIR(_entry_mode(project, problems)) and not _claude_provider_cache(
                    project, problems
                ):
                    roots.extend(_existing_trees(project, names, problems))
    if source == "openclaw":
        for workspace in root_entries:
            if workspace.match("workspace*") and stat.S_ISDIR(_entry_mode(workspace, problems)):
                roots.extend(_existing_trees(workspace, names, problems))
                files.extend(
                    p
                    for p in (workspace / "MEMORY.md", workspace / "USER.md")
                    if stat.S_ISREG(_entry_mode(p, problems, follow_symlinks=True))
                )
    files.extend(p for tree in roots for p in _walk(tree, {".md"}, problems))
    # A selected folder can contain Memory documents directly. No traversal of
    # unrelated Skills, plugins or repository documentation.
    files.extend(
        p
        for p in root_entries
        if p.suffix.lower() == ".md" and stat.S_ISREG(_entry_mode(p, problems))
    )
    return sorted(set(files))


def _revision(records: Iterable[dict[str, Any]]) -> str:
    # Each page reopens the source. Bind the complete ordered result without
    # serializing an entire catalog or transcript at once.
    digest = hashlib.sha256()
    for record in records:
        digest.update(json.dumps(record, ensure_ascii=False).encode("utf-8", "surrogatepass"))
    return digest.hexdigest()


def _content_page(
    rows: list[dict[str, Any]], offset: int, limit: int, char_offset: int
) -> dict[str, Any]:
    if char_offset < 0:
        raise ExternalHistoryError("Use char_offset >= 0.")
    budget = 6000
    items: list[dict[str, Any]] = []
    next_offset = None
    next_char_offset = 0
    for index in range(offset, min(offset + limit, len(rows))):
        row = rows[index]
        start = char_offset if index == offset else 0
        content = row["content"]
        if start > len(content):
            raise ExternalHistoryError(
                "The character offset is past the end of this entry. Read it from offset 0."
            )
        # Reserve indentation too: newline-heavy source output still fits the CLI.
        end = start
        cost = 4
        while end < len(content) and cost + (5 if content[end] == "\n" else 1) <= budget:
            cost += 5 if content[end] == "\n" else 1
            end += 1
        chunk = content[start:end]
        items.append({**row, "content": chunk, "char_offset": start, "characters": len(content)})
        budget -= cost
        if start + len(chunk) < len(content):
            next_offset, next_char_offset = index, start + len(chunk)
            break
        next_offset = index + 1 if index + 1 < len(rows) else None
        if budget < 10:
            break
    return {
        "total": len(rows),
        "items": items,
        "next_offset": next_offset,
        "next_char_offset": next_char_offset,
    }


class ExternalHistory:
    """Stateless file readers. Every path belongs to the server's filesystem."""

    def sources(self) -> list[dict[str, str]]:
        return [
            {"id": key, "name": name, "path": source_root(key, None).as_posix()}
            for key, name in SOURCES.items()
        ]

    def list(
        self,
        source: str,
        *,
        path: str | None = None,
        offset: int = 0,
        limit: int = 50,
        query: str = "",
    ) -> dict[str, Any]:
        root = source_root(source, path)
        self._page(offset, limit)
        try:
            rows, problems = _scan_sessions(source, root)
        except OSError as exc:
            raise ExternalHistoryError(
                f"Cannot read source {root.as_posix()}: {exc.strerror}."
            ) from exc
        if query:
            needle = query.casefold()
            rows = [
                row
                for row in rows
                if needle
                in (str(row["title"]) + " " + str(row["cwd"]) + " " + str(row["id"])).casefold()
            ]
        rows.sort(key=lambda row: (row["updated_at"], row["id"], row["path"]), reverse=True)
        return {
            "source": source,
            "path": root.as_posix(),
            "revision": _revision(rows),
            "total": len(rows),
            "items": rows[offset : offset + limit],
            "next_offset": offset + limit if len(rows) > offset + limit else None,
            "warnings": problems,
        }

    def read(
        self, source: str, session_id: str, *, path: str | None = None, for_import: bool = False
    ) -> ExternalSession:
        root = source_root(source, path)
        try:
            if is_file_strict(root):
                result = (
                    read_database(source, root, session_id)
                    if root.suffix.lower() in _DATABASE_SUFFIXES
                    else read_session(source, root)
                )
                if result.id != session_id:
                    raise ExternalHistoryError(
                        f"The selected file contains Session {result.id!r}, not "
                        f"{session_id!r}. Nothing was imported."
                    )
                return result
            rows, problems = _scan_sessions(source, root)
            matches = [row for row in rows if row["id"] == session_id]
            if problems and (for_import or not matches):
                raise ExternalHistoryError(
                    f"Incomplete source scan: {len(matches)} readable matches for Session "
                    f"{session_id!r}. Pass the exact source file path or retry after resolving "
                    f"the read errors. First problem: {problems[0]}"
                )
            if len(matches) != 1:
                raise ExternalHistoryError(
                    f"Session {session_id!r} has {len(matches)} matches. List sessions and "
                    f"pass the exact source file path."
                )
            result = self.read(source, session_id, path=matches[0]["path"], for_import=for_import)
            result.warnings.extend(problems)
            return result
        except _SOURCE_READ_ERRORS as exc:
            raise ExternalHistoryError(
                f"Cannot read the selected {SOURCES[source]} Session: {exc}. Nothing was imported."
            ) from exc

    def show(
        self,
        source: str,
        session_id: str,
        *,
        path: str | None = None,
        offset: int = 0,
        limit: int = 30,
        query: str = "",
        char_offset: int = 0,
    ) -> dict[str, Any]:
        self._page(offset, limit)
        session = self.read(source, session_id, path=path)
        entries: list[dict[str, Any]] = [
            {
                "ordinal": i,
                "role": e.role,
                "kind": e.kind,
                "content": e.preview if e.preview is not None else e.content,
                "timestamp": e.timestamp,
            }
            for i, e in enumerate(session.entries)
        ]
        summary = session.summary()
        revision = _revision(chain((summary,), entries))
        if query:
            entries = [
                entry for entry in entries if query.casefold() in entry["content"].casefold()
            ]
        return {
            **summary,
            "revision": revision,
            **_content_page(entries, offset, limit, char_offset),
        }

    def read_memory_document(self, source: str, path: str) -> ExternalMemory:
        item = source_root(source, path)
        try:
            if not is_file_strict(item) or item.suffix.lower() != ".md":
                raise ExternalHistoryError(
                    "Choose one Markdown Memory file from external.memories."
                )
            original = read_source_bytes(
                item, size_error=f"Memory file exceeds 256 MiB: {item.as_posix()}."
            )
            return ExternalMemory(source, item, original)
        except (OSError, UnicodeError) as exc:
            raise ExternalHistoryError(f"Cannot read Memory at {item.as_posix()}: {exc}.") from exc

    def read_memory(self, source: str, path: str) -> dict[str, Any]:
        document = self.read_memory_document(source, path)
        return {
            "path": document.path.as_posix(),
            "name": document.path.name,
            "content": document.content,
            "characters": len(document.content),
            "scope": "user" if document.path.name.upper() == "USER.MD" else "agent",
            "digest": document.digest,
        }

    def memories(
        self,
        source: str,
        *,
        path: str | None = None,
        offset: int = 0,
        limit: int = 50,
        char_offset: int = 0,
    ) -> dict[str, Any]:
        self._page(offset, limit)
        root = source_root(source, path)
        try:
            rows = []
            problems: list[str] = []
            for item in _memory_files(source, root, problems):
                try:
                    document = self.read_memory(source, item.as_posix())
                except ExternalHistoryError as exc:
                    if item == root:
                        raise
                    problems.append(str(exc))
                    continue
                content = _normalize_memory_text(document["content"])
                rows.append({**document, "content": content, "characters": len(content)})
            return {
                "source": source,
                "path": root.as_posix(),
                **_content_page(rows, offset, limit, char_offset),
                "warnings": problems,
            }
        except OSError as exc:
            raise ExternalHistoryError(f"Cannot read Memory at {root.as_posix()}: {exc}.") from exc

    @staticmethod
    def _page(offset: int, limit: int) -> None:
        if offset < 0 or not 1 <= limit <= 100:
            raise ExternalHistoryError("Use offset >= 0 and limit between 1 and 100.")


def import_metadata(session: ExternalSession) -> dict[str, Any]:
    # Match the original JSON list byte for byte so existing imports still deduplicate.
    encoder = json.JSONEncoder(sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(b"[")
    for index, entry in enumerate(session.entries):
        if index:
            digest.update(b", ")
        record = entry.to_dict()
        del record["timestamp"]
        digest.update(encoder.encode(record).encode("utf-8", errors="backslashreplace"))
    digest.update(b"]")
    return {
        "source": session.source,
        "session_id": session.id,
        "path": session.path,
        "title": session.title,
        "cwd": session.cwd,
        "digest": digest.hexdigest(),
    }


def _normalize_memory_text(content: str) -> str:
    return content.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def memory_entries(content: str) -> list[str]:
    """Split source paragraphs and bullets only outside Markdown code fences."""
    content = _normalize_memory_text(content)
    fences: dict[int, int] = {}
    if "```" in content or "~~~" in content:
        from markdown_it import MarkdownIt

        # Indentation is relative to the containing list or quote. Keep the
        # original lines and use only the parser's block boundaries.
        for token in MarkdownIt("commonmark").disable("inline").parse(content):
            if token.type == "fence" and token.map:
                fences[token.map[0]] = token.map[1]

    entries: list[str] = []
    paragraph: list[str] = []
    fence_end = 0

    def finish() -> None:
        if value := "\n".join(paragraph).strip():
            entries.append(value)
        paragraph.clear()

    for index, line in enumerate(content.split("\n")):
        if index >= fence_end:
            fence_end = fences.get(index, 0)
            if not line.strip() or line == "§":
                finish()
                continue
            if line.lstrip().startswith(("- ", "* ")):
                finish()
                line = line.lstrip()[2:]
        paragraph.append(line)
    finish()
    return entries
