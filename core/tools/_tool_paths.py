"""Interpret Tool path spellings and resolve local file and link targets."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Literal

from core.tools.contracts import ToolContractError
from core.tools.model_names import model_tool_name
from core.utils.paths import file_url_path

if TYPE_CHECKING:
    from core.tools._tool_context import ToolContext

# What a Tool does with a path it resolves; see ``ToolContext.resolve_path``.
type PathResolveAccess = Literal["read", "write", "start_dir", "display"]


def _path_argument(path: str | Path, *, windows: bool) -> str | Path:
    """Repair only padding and quoting that cannot be literal in the host grammar."""
    if windows and isinstance(path, str):
        text = path.strip()
        if len(text) >= 2 and text[0] == text[-1] == '"':
            return text[1:-1]
        # An outer tab or line break cannot belong to a Windows name. Plain
        # spaces can, so keep them literal unless part of such invalid padding.
        # In particular, a trailing space alone must still reach the write guard.
        padding_chars = " \t\r\n\v\f"
        text = path.strip(padding_chars)
        padding = (
            path[: len(path) - len(path.lstrip(padding_chars))]
            + path[len(path.rstrip(padding_chars)) :]
        )
        if text and any(character in "\t\r\n\v\f" for character in padding):
            return text
    # Single quotes are legal on Windows. POSIX also permits double quotes and
    # backslashes and outer whitespace. Path objects always remain literal.
    # Existence must not redirect a missing literal to another file.
    return path


class NulPathError(ToolContractError):
    """A literal or URL-decoded NUL, reported per entry in a multi-file change."""


class UnusablePathError(ToolContractError):
    """A path that names no file on this computer, refused before any filesystem access.

    ``reason`` completes "cannot use path X: ..." for callers that name the path
    in their own sentence, such as the change pipeline.
    """

    def __init__(self, tool_name: str, path: str, reason: str) -> None:
        self.reason = reason
        super().__init__(
            f'{model_tool_name(tool_name)} was not run: cannot use path "{path}": {reason}.'
        )


_SEPARATOR = re.compile(r"([\\/])")
_COLON_IN_NAME = (
    'Windows file and folder names cannot contain ":". Use another character, such as "-"'
)
_NO_FULL_PATH = (
    "it does not lead to a complete path on this computer. Send an absolute path, or one "
    "relative to the working directory"
)


def _local_path_text(text: str, *, windows: bool) -> str | None:
    """Return the path a ``file:`` URL names, ``text`` itself when it is no such URL.

    ``None`` for a URL naming a file on another computer. On POSIX ``file:``
    must be followed by ``/``, since ``file:notes.txt`` is a legal file name there.
    """
    if text[:5].casefold() != "file:" or not (windows or text[5:6] == "/"):
        return text
    return file_url_path(text)


def _names(path: PurePath) -> tuple[str, ...]:
    return path.parts[1:] if path.anchor else path.parts


def _windows_name_problem(text: str, candidate: PurePath, access: PathResolveAccess) -> str | None:
    """Return why Windows cannot use the names of ``candidate``, or ``None``.

    A ``:`` inside a name makes Windows read the path as another drive's current
    folder or an alternate data stream; in a folder name it can lead to a file
    outside the working directory. A final name keeps one for a read, which
    opens that stream; a change or a working directory could only fail on it.
    Windows drops the dots and spaces that end a name, so a change refuses such
    a name and names the path it would change instead; a read just opens it.
    """
    if re.match(r'^\s*\[\s*"', text):
        return "this looks like a list of paths. Send one path as plain text"
    names = _names(candidate)
    if any(":" in name for name in names[:-1]) or (access != "read" and names and ":" in names[-1]):
        return _COLON_IN_NAME
    if access != "write" or all(name in {".", ".."} or name[-1:] not in " ." for name in names):
        return None
    pieces = _SEPARATOR.split(text)
    kept = [
        piece if piece in {".", ".."} or _SEPARATOR.fullmatch(piece) else piece.rstrip(" .")
        for piece in pieces
    ]
    if any(piece and not shortened for piece, shortened in zip(pieces, kept, strict=True)):
        return "Windows file and folder names cannot end with a dot or space. Choose another name"
    named = "".join(kept)
    return (
        "Windows drops the dot or space at the end of a file or folder name, so this path "
        f'names "{named}". Send "{named}" if you mean that path'
    )


def _drive_relative_problem(text: str, candidate: Path) -> str:
    """Explain a drive letter without ``/`` after it, as in ``D:notes.txt``."""
    drive = candidate.drive
    rest = text[len(drive) :] if text[: len(drive)].casefold() == drive.casefold() else text
    return (
        f'"{drive}" needs "/" after it. Send "{drive}/{rest}" for that path on drive {drive}, '
        f'or "{rest}" for one in the working directory'
    )


def path_target(context: ToolContext, path: str | Path, *, access: PathResolveAccess) -> Path:
    """Interpret an explicit Tool path while retaining its lexical identity."""
    windows = os.name == "nt"
    spelling = _path_argument(path, windows=windows)
    if isinstance(spelling, str):
        try:
            local = _local_path_text(spelling, windows=windows)
        except ValueError as error:
            # Malformed URL authorities (e.g. an unclosed IPv6 bracket) are
            # argument errors, before any access or change has taken place.
            raise UnusablePathError(context.tool_name, spelling, _NO_FULL_PATH) from error
        if local is None:
            raise UnusablePathError(
                context.tool_name,
                spelling,
                "it names a file on another computer. Send the path of a file on this computer",
            )
        spelling = local
    # A file URL can introduce a NUL only once its percent escapes are decoded.
    if "\x00" in str(path) or "\x00" in str(spelling):
        name = context.model_tool_name()
        raise NulPathError(
            f"{name} was not run: the path {json.dumps(str(path))} contains a NUL "
            f"character (U+0000), which no file path can contain. Remove it and call "
            f"{name} again."
        )
    candidate = Path(spelling)
    # Windows invents a sibling home for ~name; that spelling is an ordinary
    # filename here. An explicitly relative ./~name is literal on every host.
    if str(spelling).startswith("~") and (os.name != "nt" or candidate.parts[0] == "~"):
        candidate = candidate.expanduser()
    problem = _windows_name_problem(str(spelling), candidate, access) if windows else None
    # Joining with a cwd on the same drive would hide the ambiguous spelling.
    if problem is None and candidate.drive and not candidate.root:
        problem = _drive_relative_problem(str(spelling), candidate)
    target = candidate if candidate.is_absolute() else context.effective_cwd / candidate
    if problem is None and not target.is_absolute():
        problem = _NO_FULL_PATH
    if problem is not None:
        raise UnusablePathError(context.tool_name, str(path), problem)
    return target


def resolve_target(
    tool_name: str, path: str | Path, target: Path, *, follow_final_link: bool
) -> Path:
    if follow_final_link or target.name in {"", ".", ".."}:
        resolved = target.resolve()
    else:
        resolved = target.parent.resolve() / target.name
    if not resolved.is_absolute():
        # ntpath.realpath falls back to a drive-relative result for a stream
        # name below a missing folder.
        colon = any(":" in name for name in _names(target))
        raise UnusablePathError(tool_name, str(path), _COLON_IN_NAME if colon else _NO_FULL_PATH)
    return resolved
