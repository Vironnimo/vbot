"""Index and snapshot an operator-selected SSH working tree through SFTP."""

from __future__ import annotations

import posixpath
import stat
import time
from collections.abc import Sequence
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from pathspec import GitIgnoreSpec

from core.attachments import sniff_media_type
from core.chat.content_blocks import FileMentionBlock
from core.chat.file_mentions import (
    MENTION_FILE_LIST_LIMIT,
    MENTION_FILE_LIST_TIMEOUT_SECONDS,
    MENTION_INLINE_MAX_BYTES,
    MentionDirectory,
    MentionEntry,
    MentionIndex,
    SshMentionRead,
    _degraded,
    _name_order,
)
from core.computers.ssh import SshDirectory
from core.utils.directory_listing import (
    DIRECTORY_LISTING_LIMIT,
    DirectoryListingError,
    ListingPathError,
)

if TYPE_CHECKING:
    from core.computers.ssh import SftpClient


type _IgnoreRules = tuple[tuple[str, GitIgnoreSpec], ...]
_IGNORED = frozenset({".git", "__pycache__"})
_IGNORE_FILES = (".gitignore", ".ignore", ".rgignore")
_IGNORE_BYTES = 128 * 1024


def _child(root: str, relative: str) -> str:
    if relative.startswith("/") or ".." in PurePosixPath(relative).parts:
        raise ListingPathError("Choose a directory inside the SSH working directory.")
    return posixpath.join(root, relative) if relative else root


def _inside(root: str, path: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _rules(
    client: SftpClient,
    path: str,
    relative: str,
    names: Sequence[tuple[str, int]],
    inherited: _IgnoreRules,
) -> _IgnoreRules:
    files = {name for name, mode in names if stat.S_ISREG(mode)}
    lines: list[str] = []
    for name in _IGNORE_FILES:
        if name in files:
            source = posixpath.join(path, name)
            lines.extend(
                client.read_bytes(source, limit=_IGNORE_BYTES)
                .decode("utf-8", "replace")
                .splitlines()
            )
    return (*inherited, (relative, GitIgnoreSpec.from_lines(lines))) if lines else inherited


def _ignored(relative: str, *, directory: bool, rules: _IgnoreRules) -> bool:
    if relative.rsplit("/", 1)[-1].casefold() in _IGNORED:
        return True
    path = relative + "/" if directory else relative
    ignored = False
    for base, spec in rules:
        match = spec.check_file(path.removeprefix(base + "/") if base else path, separators=["/"])
        if match.include is not None:
            ignored = match.include
    return ignored


def _children(client: SftpClient, path: str, limit: int) -> tuple[list[tuple[str, int]], bool]:
    entries, truncated = client.scandir(path, limit=limit)
    return [(name, info.mode) for name, info in entries], truncated


def list_index(root: SshDirectory) -> MentionIndex:
    deadline = time.monotonic() + MENTION_FILE_LIST_TIMEOUT_SECONDS
    files: list[str] = []
    directories: set[str] = set()
    truncated = False
    with root.sftp() as client:
        base = client.realpath(root.path)
        work: list[tuple[str, _IgnoreRules]] = [("", ())]
        while work:
            if time.monotonic() >= deadline:
                truncated = True
                break
            relative, inherited = work.pop()
            path = _child(base, relative)
            if not _inside(base, client.realpath(path)):
                continue
            entries, cut = _children(client, path, MENTION_FILE_LIST_LIMIT)
            truncated |= cut
            rules = _rules(client, path, relative, entries, inherited)
            for name, mode in entries:
                if time.monotonic() >= deadline:
                    truncated = True
                    work.clear()
                    break
                candidate = posixpath.join(relative, name)
                directory = stat.S_ISDIR(mode)
                if _ignored(candidate, directory=directory, rules=rules):
                    continue
                if directory:
                    work.append((candidate, rules))
                    directories.add(candidate)
                elif stat.S_ISREG(mode):
                    files.append(candidate)
                if len(files) + len(directories) >= MENTION_FILE_LIST_LIMIT:
                    truncated = True
                    work.clear()
                    break
    return MentionIndex(
        tuple(sorted(files, key=_name_order)),
        tuple(sorted(directories, key=_name_order)),
        truncated,
    )


def list_entries(root: SshDirectory, directory: str) -> MentionDirectory:
    deadline = time.monotonic() + MENTION_FILE_LIST_TIMEOUT_SECONDS
    parts = PurePosixPath(directory).parts
    with root.sftp() as client:
        base = client.realpath(root.path)
        _child(base, directory)
        rules: _IgnoreRules = ()
        ignored_parent = False
        relative = ""
        for depth in range(len(parts) + 1):
            if time.monotonic() >= deadline:
                raise DirectoryListingError("timeout", "The SSH directory listing timed out.")
            path = client.realpath(_child(base, relative))
            if not _inside(base, path):
                raise ListingPathError("Choose a directory inside the SSH working directory.")
            entries, truncated = _children(client, path, DIRECTORY_LISTING_LIMIT)
            rules = _rules(client, path, relative, entries, rules)
            if depth < len(parts):
                relative = posixpath.join(relative, parts[depth])
                ignored_parent |= _ignored(relative, directory=True, rules=rules)
        result: list[MentionEntry] = []
        for name, mode in entries:
            if time.monotonic() >= deadline:
                truncated = True
                break
            if stat.S_ISLNK(mode):
                target = posixpath.join(path, name)
                try:
                    if not _inside(base, client.realpath(target)):
                        continue
                    mode = client.stat(target).mode
                except FileNotFoundError:
                    continue
            directory_entry = stat.S_ISDIR(mode)
            if not directory_entry and not stat.S_ISREG(mode):
                continue
            item = posixpath.join(relative, name)
            result.append(
                MentionEntry(
                    name,
                    "directory" if directory_entry else "file",
                    ignored_parent or _ignored(item, directory=directory_entry, rules=rules),
                )
            )
    return MentionDirectory(
        tuple(
            sorted(result, key=lambda entry: (entry.kind != "directory", *_name_order(entry.name)))
        ),
        truncated,
    )


def snapshot(
    root: SshDirectory, base: str, client: SftpClient, mention: str
) -> tuple[FileMentionBlock, SshMentionRead | None]:
    # A selected file can disappear between the picker and submission. Transport
    # or permission errors instead reject the submission with the actual cause.
    try:
        path = client.realpath(_child(base, mention))
        if not _inside(base, path):
            raise ListingPathError("Choose a file inside the SSH working directory.")
        info = client.stat(path)
        if not stat.S_ISREG(info.mode):
            return _degraded(mention, "missing"), None
        if info.size > MENTION_INLINE_MAX_BYTES:
            return _degraded(mention, "too_large", info.size), None
        raw = client.read_bytes(path, limit=MENTION_INLINE_MAX_BYTES)
    except FileNotFoundError:
        return _degraded(mention, "missing"), None
    if not sniff_media_type(raw, posixpath.basename(path)).startswith("text/"):
        return _degraded(mention, "not_text", len(raw)), None
    return (
        FileMentionBlock(
            type="file_mention",
            path=mention,
            status="inlined",
            text=raw.decode("utf-8", errors="replace"),
            size_bytes=len(raw),
        ),
        SshMentionRead(root, path, raw),
    )
