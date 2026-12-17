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
    MENTION_INLINE_MAX_BYTES,
    MentionDirectory,
    MentionEntry,
    MentionIndex,
    SshMentionRead,
    _degraded,
    _name_order,
)
from core.computers.ssh import SshDirectory, SshError
from core.utils.directory_listing import (
    DIRECTORY_LISTING_LIMIT,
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


class _PickerRoot:
    """Remote canonical root and the spellings verified on this connection."""

    def __init__(self, client: SftpClient, directory: SshDirectory, *, draft: bool) -> None:
        self.client = client
        self.path = client.realpath(directory.path)
        self.draft = draft
        self.directory = directory
        self.variants: dict[str, bool] = {}

    def contains(self, path: str) -> bool:
        base = self.path.rstrip("/")
        if path == base or path.startswith(base + "/"):
            return True
        # Split at the same component boundary even for an SFTP drive root.
        parts = path.split("/")
        depth = len(base.split("/"))
        variant = "/".join(parts[:depth])
        if variant.lower() != base.lower():
            return False
        if self.directory.platform == "windows":
            return True
        if not self.draft:
            return False
        if variant not in self.variants:
            try:
                self.variants[variant] = self._same_root(base, variant)
            except SshError:
                raise
            except OSError:
                self.variants[variant] = False
        return self.variants[variant]

    def _same_root(self, base: str, variant: str) -> bool:
        # REALPATH can preserve the client's spelling on a case-insensitive
        # server. If it does, prove that both traversable spellings identify
        # the only matching entry at each differing component.
        client = self.client
        if client.realpath(variant).rstrip("/") == base:
            return True
        if not stat.S_ISDIR(client.stat(variant).mode):
            return False
        parent = "/"
        for selected, other in zip(
            base.strip("/").split("/"), variant.strip("/").split("/"), strict=True
        ):
            if selected != other:
                entries, cut = client.scandir(parent, limit=DIRECTORY_LISTING_LIMIT)
                if cut or sum(name.lower() == selected.lower() for name, _ in entries) != 1:
                    return False
            parent = posixpath.join(parent, selected)
        return True


def _remaining(deadline: float) -> float:
    timeout = deadline - time.monotonic()
    if timeout <= 0:
        raise TimeoutError("The SSH directory listing timed out.")
    return timeout


def _rules(
    client: SftpClient,
    path: str,
    relative: str,
    names: Sequence[tuple[str, int]] | None,
    inherited: _IgnoreRules,
) -> _IgnoreRules:
    modes = dict(names) if names is not None else None
    for name in _IGNORE_FILES:
        source = posixpath.join(path, name)
        try:
            mode = (
                modes.get(name, 0)
                if modes is not None
                else client.stat(source, follow_symlinks=False).mode
            )
            if not stat.S_ISREG(mode):
                continue
            raw = client.read_bytes(source, limit=_IGNORE_BYTES)
            spec = GitIgnoreSpec.from_lines(raw.decode("utf-8", "replace").splitlines())
        except SshError:
            raise
        except OSError, ValueError:
            # An absent, unreadable, oversized or malformed ignore file only
            # removes this source of rules; other ignore files still apply.
            continue
        inherited = (*inherited, (relative, spec))
    return inherited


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


def list_index(root: SshDirectory, draft: bool, deadline: float) -> MentionIndex:
    files: list[str] = []
    directories: set[str] = set()
    truncated = False
    try:
        with root.sftp(timeout=_remaining(deadline)) as client:
            anchor = _PickerRoot(client, root, draft=draft)
            base = anchor.path
            work: list[tuple[str, _IgnoreRules]] = [("", ())]
            while work:
                _remaining(deadline)
                relative, inherited = work.pop()
                path = _child(base, relative)
                try:
                    if not anchor.contains(client.realpath(path)):
                        continue
                    entries, cut = _children(client, path, MENTION_FILE_LIST_LIMIT)
                except SshError:
                    raise
                except OSError:
                    if not relative:
                        raise
                    continue
                truncated |= cut
                rules = _rules(client, path, relative, None if cut else entries, inherited)
                for name, mode in entries:
                    _remaining(deadline)
                    candidate = posixpath.join(relative, name)
                    directory = stat.S_ISDIR(mode)
                    if _ignored(candidate, directory=directory, rules=rules):
                        continue
                    if directory:
                        if len(work) < MENTION_FILE_LIST_LIMIT:
                            work.append((candidate, rules))
                        else:
                            truncated = True
                    elif stat.S_ISREG(mode):
                        if len(files) == MENTION_FILE_LIST_LIMIT:
                            truncated = True
                            work.clear()
                            break
                        files.append(candidate)
                        parent = relative
                        while parent and parent not in directories:
                            directories.add(parent)
                            parent = posixpath.dirname(parent)
        _remaining(deadline)
    except TimeoutError:
        truncated = True
    except SshError:
        if time.monotonic() < deadline:
            raise
        truncated = True
    return MentionIndex(
        tuple(sorted(files, key=_name_order)),
        tuple(sorted(directories, key=_name_order)),
        truncated,
    )


def list_entries(
    root: SshDirectory, directory: str, draft: bool, deadline: float
) -> MentionDirectory:
    parts = PurePosixPath(directory).parts
    with root.sftp(timeout=_remaining(deadline)) as client:
        anchor = _PickerRoot(client, root, draft=draft)
        base = anchor.path
        _child(base, directory)
        rules: _IgnoreRules = ()
        ignored_parent = False
        relative = ""
        path = base
        for name in parts:
            _remaining(deadline)
            rules = _rules(client, path, relative, None, rules)
            relative = posixpath.join(relative, name)
            ignored_parent |= _ignored(relative, directory=True, rules=rules)
            path = client.realpath(_child(base, relative))
            if not anchor.contains(path):
                raise ListingPathError("Choose a directory inside the SSH working directory.")
        entries, truncated = _children(client, path, DIRECTORY_LISTING_LIMIT)
        rules = _rules(client, path, relative, None if truncated else entries, rules)
        result: list[MentionEntry] = []
        for name, mode in entries:
            # Direct entries also confirm typed mentions. A timeout cannot
            # stand in for a directory in which a file was not found.
            _remaining(deadline)
            if stat.S_ISLNK(mode):
                target = posixpath.join(path, name)
                try:
                    if not anchor.contains(client.realpath(target)):
                        continue
                    mode = client.stat(target).mode
                except SshError:
                    raise
                except OSError:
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
    # An empty directory has no loop iteration to check the elapsed time.
    _remaining(deadline)
    return MentionDirectory(
        tuple(
            sorted(result, key=lambda entry: (entry.kind != "directory", *_name_order(entry.name)))
        ),
        truncated,
    )


def snapshot(root: _PickerRoot, mention: str) -> tuple[FileMentionBlock, SshMentionRead | None]:
    # Keep file-level failures in the corresponding block. A lost connection
    # prevents fetching the working tree and must reach the caller.
    client = root.client
    try:
        path = client.realpath(_child(root.path, mention))
        if not root.contains(path):
            raise ListingPathError("Choose a file inside the SSH working directory.")
        info = client.stat(path)
        if not stat.S_ISREG(info.mode):
            return _degraded(mention, "missing"), None
        if info.size > MENTION_INLINE_MAX_BYTES:
            return _degraded(mention, "too_large", info.size), None
        try:
            raw = client.read_bytes(path, limit=MENTION_INLINE_MAX_BYTES)
        except ValueError:
            # read_bytes checks the opened file as well, in case it grew.
            return _degraded(mention, "too_large"), None
    except SshError:
        raise
    except FileNotFoundError:
        return _degraded(mention, "missing"), None
    except OSError:
        return _degraded(mention, "unreadable"), None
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
        SshMentionRead(root.directory, path, raw),
    )
