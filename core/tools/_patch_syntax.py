"""Patch text syntax, parsed operations, and structured patch failures.

``_parse`` reads the advertised V4A form, tolerating its common framing
mistakes, into ordered operations. Other patch dialects (unified diffs,
SEARCH/REPLACE blocks) fail as text before a file header. Parsing reads no
files; matching happens in ``_edit_engine.py``.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from core.tools._ssh_files import FileTarget, SshFile
from core.tools.tools import JsonObject
from core.utils.paths import model_path

_HEADERS_HELP = (
    "*** Update File: <path>, *** Add File: <path>, *** Delete File: <path> or "
    "*** Move File: <from> -> <to>"
)

_MESSAGES = {
    "invalid_patch": "Patch line {line} cannot be read: {text}",
    "unified_diff": (
        "Patch line {line} starts a unified diff: {text}\nUse *** Update File: <path> "
        "with @@ and the changed lines between *** Begin Patch and *** End Patch."
    ),
    "empty_path": (
        "Patch line {line} has no usable file path: {text}. Put the file name after the header."
    ),
    "nul_path": (
        "{where} contains a NUL character (U+0000) in the file path. Remove that character."
    ),
    "before_header": (
        "Patch line {line} comes before any file header: {text}\n"
        f"File headers are {_HEADERS_HELP}.\n"
        "Name each file before its changes, like this:\n"
        "*** Begin Patch\n*** Update File: <path>\n@@\n-old line\n+new line\n*** End Patch"
    ),
    "after_end": (
        "Patch line {line} follows *** End Patch: {text}\nMove it above *** End Patch or remove it."
    ),
    "unknown_marker": (
        "Patch line {line} is not a patch instruction: {text}\n"
        f"File headers are {_HEADERS_HELP}."
    ),
    "no_body": (
        "Patch line {line} follows *** {action} File, which takes no lines: {text}. "
        "Put content changes under *** Update File: <path>."
    ),
    "before_eof": (
        "Patch line {line} has *** End of File before the changes it ends. "
        "Put it after the lines that change the end of the file or omit it."
    ),
    "add_before_eof": (
        "Patch line {line} starts the new file with the marker *** End of File. "
        "To add it as text, write +{text}. Otherwise omit the marker."
    ),
    "after_eof": (
        "Patch line {line} follows {marker}: {text}\n"
        "Put the marker after the last line of the file."
    ),
    "move_syntax": (
        "Patch line {line} needs a source and a destination: *** Move File: <from> -> <to>."
    ),
    "open_fence": (
        "The patch opens a ``` fence but does not close it. "
        "Close the fence or send plain patch text."
    ),
    "empty_update": (
        "*** Update File: {path} has no changes below it. Add @@ and the lines to change: "
        "- for removed lines, + for added lines, a leading space for unchanged lines."
    ),
    "no_changes": (
        f"The patch names no file changes. Start with a file header ({_HEADERS_HELP}) "
        "followed by the lines to change."
    ),
    "invalid_add_line": (
        "Patch line {line} in an *** Add File body starts with @@: {text}\n"
        "Add File takes the whole new file as + lines, without @@ blocks. To change part of "
        "an existing file, use *** Update File. To add a line that starts with @@, write it "
        "with a leading +."
    ),
    "add_minus_line": (
        "{where}: patch line {line} in the *** Add File body starts with - instead of +: "
        "{text}\nThe file exists, and Add File replaces all of its content. To change part of "
        "the file, use *** Update File. To replace the whole file, start every line of the "
        "new content with +."
    ),
    "path_mismatch": (
        "path is {path}, but the patch changes {other}. Send only the patch, or a path "
        "that matches it."
    ),
    "invalid_path": "Cannot use path {path}: {reason}.",
    "file_not_found": "File not found: {path}.",
    "directory": "{path} is a directory. Give the path of the file inside it.",
    "not_a_file": "{path} is not a regular file. Give the path of a regular file.",
    "destination_exists": (
        "Cannot move to {path}: it already exists. Delete it earlier in the same patch or "
        "choose another destination."
    ),
    "path_redirected": (
        "{path} now leads to another file than when this patch started, because a link on "
        "its way changed. Send this change again in a separate call."
    ),
    "overlapping_paths": (
        "{path} is used both as a file and as a folder of another path in this patch. "
        "Send these changes in separate calls."
    ),
    "binary_file": (
        "{path} is a binary file, so its text cannot be patched; Delete File and Move File "
        "still work on it."
    ),
    "nul_text": (
        "{path}: the new text contains a NUL character (U+0000), which only binary files "
        "hold. To produce that character in source code, write its escape sequence instead, "
        "such as \\x00."
    ),
    "unsupported_encoding": (
        "{path} is not UTF-8 text. Read it with an explicit encoding, then use an editor "
        "that preserves that encoding."
    ),
    "bom_encoding": (
        "{path} uses {encoding} with a byte order mark; text edits require UTF-8. "
        "Use an editor that preserves {encoding} to change this file."
    ),
    "ambiguous_indent": (
        "{where}: the copied lines lost different amounts of indentation. "
        "Copy the current lines with their indentation and resend this block."
    ),
    "ambiguous_match": (
        "{where}: the lines to replace occur {occurrences} times ({lines}). Add unchanged "
        "lines around the change until it matches once, or start the block with an @@ line "
        "naming an earlier line, such as the enclosing function: the first occurrence after "
        "that line is changed."
    ),
    "ambiguous_patch_copy": (
        "{where}: the lines to replace do not match the file exactly and resemble "
        "{occurrences} places ({lines}). Copy the current lines of the one to change "
        "exactly, with enough unchanged lines around them to tell it apart."
    ),
    "ambiguous_replacement": (
        "{where}: old_string matches {occurrences} places ({lines}). Include more of the "
        "surrounding text so it matches once, or set replace_all to true to change every "
        "match."
    ),
    "ambiguous_copy": (
        "{where}: old_string does not match the file exactly and resembles {occurrences} "
        "places ({lines}). Copy the current text of the one to change into old_string, with "
        "enough surrounding text to tell it apart."
    ),
    "text_not_found": "{where}: the lines to replace were not found.",
    "typography_mismatch": (
        "{where}: this rewrite cannot preserve the file's typography safely. "
        "Send a smaller old_string and new_string, or copy the file's exact "
        "characters into old_string."
    ),
    "context_lines_not_found": "{where}: the context lines around the + lines were not found.",
    "old_text_not_found": "{where}: old_string was not found.",
    "line_join": (
        "{where}: new_string is old_string without its final line break, so this edit would "
        "only join the line {line} with the next line, {next}. Leave this edit out; to join "
        "the two lines, include the next line in old_string and new_string."
    ),
    "blank_line_join": (
        "{where}: new_string is old_string without its final line break, so this edit would "
        "only delete the blank line after the line {line}. Leave this edit out; to delete "
        "that blank line, end old_string with two line breaks and new_string with one."
    ),
    "eof_not_found": (
        "{where}: the file does not end with the lines before *** End of File. That marker "
        "changes only the end of the file; to change these lines where they are, leave it out."
    ),
    "eof_after_hint": (
        '{where}: *** End of File adds the lines at the end of the file, but the @@ line "{hint}" '
        "is not the last line. To add them after that line, leave out *** End of File; to add "
        "them at the end of the file, leave out the @@ line."
    ),
    "not_after_hint": (
        '{where}: the lines to replace are not after the @@ line "{hint}"; they are at '
        "{lines}, above it. After @@, put a line above them, such as the first line of the "
        "enclosing function, or leave @@ empty."
    ),
    "line_numbered_content": (
        "{where}: the lines carry line-number prefixes (such as 12| ) from read output "
        "that do not fit the file. Send the file's lines without the prefixes."
    ),
    "context_not_found": (
        '{where}: the @@ line "{hint}" was not found. After @@, put one complete line from '
        "the file, such as the first line of the enclosing function, or leave @@ empty."
    ),
    "context_block_not_found": (
        '{where}: the lines of the @@ block "{hint}" above the lines to replace were not found '
        "together. That block has no - or + line, so it only locates the lines to replace. "
        "Copy its lines exactly from the file, or leave that block out."
    ),
    "ambiguous_context": (
        '{where}: the @@ line "{hint}" occurs {occurrences} times ({lines}). Put a line '
        "after @@ that occurs once, or add a second @@ line below it to narrow the place."
    ),
    "file_exists": (
        "{where}: the text to replace is empty, which creates a file, but the file already "
        "has content. Send the current text to replace, or Add File to replace the whole file."
    ),
    "no_newline_position": (
        "{where}: the no-newline marker applies only to the last line of a file. "
        "Remove the marker to keep the following lines."
    ),
    "conflicting_move": (
        "Patch line {line} moves the file to {second}, but an earlier line moves it to "
        "{first}. Keep one destination; use separate *** Move File operations for "
        "successive moves."
    ),
    "file_changed": (
        "{path} changed on disk while this patch ran. Read it and resend the unfinished changes."
    ),
}


@dataclass(frozen=True)
class _EditRef:
    """One replacement request's 1-based position, independent of write grouping.

    The patch dialect omits the total when naming several edits. Both dialects
    leave a single edit unlabelled, but it still has an identity.
    """

    number: int
    total: int
    dialect: Literal["edit", "apply_patch"] = "edit"

    @property
    def short(self) -> str:
        return f"edit {self.number}"

    @property
    def label(self) -> str:
        if self.total == 1:
            return ""
        return self.short if self.dialect == "apply_patch" else f"{self.short} of {self.total}"


class _PatchError(Exception):
    """A patch failure whose message names paths the way the caller shows them.

    ``values`` may hold ``Path`` objects; ``text(shown)`` renders them with the
    caller's path presentation. ``template`` selects a message other than the
    one named by ``code``; ``message`` is literal text used as-is.
    """

    def __init__(
        self,
        code: str,
        *,
        details: JsonObject | None = None,
        message: str | None = None,
        template: str | None = None,
        edit: _EditRef | None = None,
        **values: object,
    ):
        self.edit = edit
        self.code = code
        self.details = details or {}
        self.values = values
        self._message = message
        self._template = template or code
        super().__init__(self.text())

    def text(
        self,
        shown: Callable[[FileTarget], str] = model_path,
        templates: Mapping[str, str] | None = None,
    ) -> str:
        """Render the message; ``templates`` replaces the wording of some templates."""
        if self._message is not None:
            return self._message
        values = {
            k: shown(v) if isinstance(v, (Path, SshFile)) else v for k, v in self.values.items()
        }
        if "path" in values:
            label = values.get("label")
            values.setdefault("where", f"{values['path']}, {label}" if label else values["path"])
        template = (templates or {}).get(self._template, _MESSAGES[self._template])
        return template.format(**values)


def quoted(text: str, quote: str = "") -> str:
    """Quote file or call text for a message, character for character.

    Unlike ``repr``, a backslash or quote stays single, as the file holds it:
    an Agent copies the quoted text into its next call. Whitespace stays too,
    and the quotes show where trailing spaces end. Only characters that show
    nothing and are not whitespace (zero-width characters, the byte order mark,
    control characters) are spelled as escapes, such as ``\\u200b``. ``quote``
    sets the quote character, such as one for two texts compared side by side.
    """
    shown = "".join(
        char if char.isprintable() or char.isspace() else char.encode("unicode_escape").decode()
        for char in text
    )
    quote = quote or ('"' if "'" in text and '"' not in text else "'")
    return f"{quote}{shown}{quote}"


@dataclass
class _Replacement:
    """Replace text (``old_string``) where it occurs, also within lines."""

    old: str
    new: str
    replace_all: bool = False


@dataclass
class _Hunk:
    hints: list[str] = field(default_factory=list)
    lines: list[tuple[str, str]] = field(default_factory=list)
    eof: bool = False
    no_newline: bool = False
    precise_only: bool = False
    replacement: _Replacement | None = None
    edit: _EditRef | None = None
    hunk_number: int | None = None
    # Positions in ``lines`` of lines written without a prefix, read as unchanged.
    bare: list[int] = field(default_factory=list)
    # That *** End of File also ends a patch without *** End Patch, so it may only close it.
    closing_eof: bool = False
    # The same change with Secret values read back as the reference texts they
    # replaced, for a file that holds those texts (``_edit_engine.with_literal_readings``).
    literal: _Hunk | None = field(default=None, repr=False, compare=False)
    # In a literal reading: the reference texts it keeps as text.
    kept_references: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        if self.edit is not None:
            return self.edit.label
        return f"hunk {self.hunk_number}" if self.hunk_number is not None else ""

    def changes_text(self) -> bool:
        if self.replacement is not None:
            return self.replacement.old != self.replacement.new
        return any(prefix in "+-" for prefix, _ in self.lines)

    def is_identity(self) -> bool:
        """Whether applying the hunk leaves the text it locates as it is."""
        if self.replacement is not None:
            return self.replacement.old == self.replacement.new
        old = [text for prefix, text in self.lines if prefix in " -"]
        return old == [text for prefix, text in self.lines if prefix in " +"]


@dataclass
class _Operation:
    action: str
    path: str
    destination: str | None = None
    hunks: list[_Hunk] = field(default_factory=list)
    # Adjacent Delete + Add replaces this directory entry, including a final link.
    replace_entry: bool = False
    # An empty old_string is an Add, even when it has no content hunk.
    creation: _EditRef | None = None
    # Line ending for a file this Add creates; existing files keep their own.
    newline: str = "\n"
    # The first Add body line written with a leading - (patch line, text): content
    # of a new file, but a removal the Add cannot apply where it replaces a file.
    minus_line: tuple[int, str] | None = None
    # When whole-file text omits its final line break, follow the replaced file.
    # A new or empty file gets a break. A patch can explicitly omit it.
    keeps_final_break: bool = False

    def edits(self) -> tuple[_EditRef, ...]:
        if self.creation is not None:
            return (self.creation,)
        return tuple(h.edit for h in self.hunks if h.edit is not None)


_ACTIONS = {
    "add": "add",
    "create": "add",
    "new": "add",
    "update": "update",
    "edit": "update",
    "modify": "update",
    "delete": "delete",
    "remove": "delete",
    "move": "move",
    "rename": "move",
}
_HEADER = re.compile(
    r"\*{3}\s*(add|create|new|update|edit|modify|delete|remove|move|rename)\s+file\s*:\s*(.*)",
    re.IGNORECASE,
)
_BEGIN = re.compile(r"\*{3}\s*begin\s+patch\s*", re.IGNORECASE)
_END = re.compile(r"\*{3}\s*end\s+patch\s*", re.IGNORECASE)
_QUOTED_MOVE = re.compile(r"""(["'`])(.*?)\1 +-> +(.*)""")
_MOVE_TO = re.compile(r"\*{3}\s*move\s+to\s*:\s*(.*)", re.IGNORECASE)
_END_OF_FILE = re.compile(r"\*{3}\s*end\s+of\s+file\s*", re.IGNORECASE)
_NO_NEWLINE = "\\ No newline at end of file"
_FENCE = re.compile(r"```[\w+.-]*\s*")


def _clip(text: str) -> str:
    return text[:200]


def _clean_path(text: str) -> str:
    """Strip padding outside a header path, keeping quoted whitespace literal."""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "`'\"":
        text = text[1:-1]
    return text


def _check_header_path(path: str, line: str, number: int) -> None:
    # A Move header can also have a NUL in the destination.
    if "\x00" in line:
        raise _PatchError(
            "invalid_patch", template="nul_path", where=f"Patch line {number} {quoted(_clip(line))}"
        )
    if not path:
        raise _PatchError("invalid_patch", template="empty_path", line=number, text=_clip(line))


def _move_paths(text: str, line: int) -> tuple[str, str]:
    """Split separately quoted paths before unquoting the entire move expression."""
    if match := _QUOTED_MOVE.fullmatch(text):
        source, destination = match[2], _clean_path(match[3])
    else:
        source, _, destination = _clean_path(text).partition(" -> ")
        source, destination = _clean_path(source), _clean_path(destination)
    if not destination:
        raise _PatchError("invalid_patch", template="move_syntax", line=line)
    return source, destination


def _same_path(left: str, right: str, *, windows: bool) -> bool:
    """Compare explicit targets without changing what the host will resolve."""

    def key(value: str) -> str:
        if windows:
            value = value.replace("\\", "/")
        # A leading ./ can make an absolute path, home expansion, quoted
        # path, drive or file URL literal. Never turn one into the other.
        relative = re.sub(r"^(?:\./)+", "", value)
        if relative.startswith(("/", "~", '"')) or ":" in relative.partition("/")[0]:
            return value
        return relative

    return key(left) == key(right)


def _patch_lines(patch: str) -> list[str]:
    """Split patch text into lines without surrounding blanks or one enclosing fence."""
    lines = patch.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    # Strip only an enclosing Markdown fence, never quoted or prefixed content.
    if lines and _FENCE.fullmatch(lines[0].strip()):
        if lines[-1].strip() != "```":
            raise _PatchError("invalid_patch", template="open_fence")
        lines = lines[1:-1]
    return lines


def _parse(
    patch: str, default_path: str | None = None, *, windows: bool = os.name == "nt"
) -> list[_Operation]:
    """Parse V4A patch text into ordered operations.

    ``default_path`` is the file a call names outside the patch text; a patch
    without file headers then changes that file, and headers must agree with it.
    """
    lines = _patch_lines(patch)
    for number, line in enumerate(lines, 1):
        if _BEGIN.fullmatch(line) or not line.strip():
            continue
        if line.startswith("diff --git ") or (
            line.startswith("--- ") and number < len(lines) and lines[number].startswith("+++ ")
        ):
            raise _PatchError(
                "invalid_patch", template="unified_diff", line=number, text=_clip(line)
            )
        break
    headers = any(_HEADER.fullmatch(line) for line in lines)
    operations = _parse_v4a(lines, None if headers else default_path)
    if default_path is not None:
        for operation in operations:
            if not _same_path(operation.path, default_path, windows=windows):
                raise _PatchError(
                    "invalid_arguments",
                    template="path_mismatch",
                    path=default_path,
                    other=operation.path,
                )
    _check_operations(operations, len(lines))
    return operations


def _check_operations(operations: list[_Operation], line_count: int) -> None:
    for operation in operations:
        if operation.action == "update" and not operation.hunks and not operation.destination:
            raise _PatchError("invalid_patch", template="empty_update", path=operation.path)
    if not operations:
        raise _PatchError("no_changes")
    if not any(
        op.action != "update" or op.destination or any(h.changes_text() for h in op.hunks)
        for op in operations
    ):
        context = [
            (op.path, [text for _, text in hunk.lines])
            for op in operations
            for hunk in op.hunks
            if hunk.lines
        ]
        raise _PatchError(
            "no_changes",
            message=(
                "The patch changes nothing: it has no - or + line, so every line under @@ "
                "stays unchanged. To replace a line, write it as a - line; to insert above a "
                "line, write the + lines before it."
            ),
            details={"context_only": context},
        )


def _parse_v4a(lines: list[str], default_path: str | None) -> list[_Operation]:
    operations: list[_Operation] = []
    current: _Operation | None = None
    hunk: _Hunk | None = None
    ended = False
    # A header repeated before Begin Patch adds no operation of its own.
    duplicate: _Operation | None = None
    # Without *** End Patch, a final *** End of File can close the patch: a Model that
    # writes it so does in every patch, also where its lines do not end the file.
    closing = (
        len(lines) - 1
        if lines and _END_OF_FILE.fullmatch(lines[-1]) and not any(map(_END.fullmatch, lines))
        else None
    )
    index = 0
    while index < len(lines):
        line = lines[index]
        number = index + 1
        index += 1
        if _BEGIN.fullmatch(line):
            if current is not None and not current.hunks and current.destination is None:
                duplicate = current
            current = None
            hunk = None
            ended = False
            continue
        if _END.fullmatch(line):
            ended = True
            continue
        header = _HEADER.fullmatch(line)
        if ended and not header:
            if not line.strip():
                continue
            raise _PatchError("invalid_patch", template="after_end", line=number, text=_clip(line))
        if header:
            ended = False
            action = _ACTIONS[header[1].lower()]
            destination = None
            if action == "move":
                path, destination = _move_paths(header[2], number)
            else:
                path = _clean_path(header[2])
            _check_header_path(path, line, number)
            repeated = duplicate if duplicate is not None else current
            duplicate = None
            # A repeated header before any body adds no operation.
            if (
                repeated is not None
                and repeated.action == action
                and action in {"add", "update"}
                and repeated.path == path
                and not repeated.hunks
                and repeated.destination is None
            ):
                current = repeated
                hunk = None
                continue
            current = _Operation(action, path, destination)
            operations.append(current)
            hunk = None
            continue
        duplicate = None
        move_to = _MOVE_TO.fullmatch(line)
        if move_to and current and current.action in {"update", "move"}:
            destination = _clean_path(move_to[1])
            _check_header_path(destination, line, number)
            if current.destination is not None and current.destination != destination:
                raise _PatchError(
                    "conflicting_move", line=number, first=current.destination, second=destination
                )
            # This is operation metadata, even when it follows a hunk. Repeating
            # the same destination adds no effect; conflicting targets never win.
            current.destination = destination
            continue
        if _END_OF_FILE.fullmatch(line):
            if hunk is None:
                if current is not None and current.action == "add":
                    raise _PatchError(
                        "invalid_patch", template="add_before_eof", line=number, text=line
                    )
                raise _PatchError("invalid_patch", template="before_eof", line=number)
            hunk.eof = True
            hunk.closing_eof = index - 1 == closing
            continue
        if current is None and default_path is not None and line.strip():
            current = _Operation("update", default_path)
            operations.append(current)
        if line.startswith("@@") and current and current.action in {"update", "move"}:
            # Explicit hunks after Move File unambiguously mean update-and-move.
            current.action = "update"
            hint = line[2:].strip()
            if "@@" in hint:
                hint = hint.split("@@", 1)[0].strip()
            if (
                hunk is not None
                and hunk.lines
                and all(prefix == " " for prefix, _ in hunk.lines)
                and not hunk.eof
                and not hunk.no_newline
            ):
                # A context-only block before another @@ is a locator for that
                # edit, not a successful mutation that may be silently ignored.
                anchor = "\n".join(text for _, text in hunk.lines)
                if anchor.strip():
                    hunk.hints.append(anchor)
                hunk.lines = []
                hunk.bare = []
            if hunk is None or hunk.lines:
                hunk = _Hunk()
                current.hunks.append(hunk)
            if hint:
                hunk.hints.append(hint)
            continue
        if line == "@@" and current and current.action == "add" and hunk is None:
            # A bare opening hunk delimiter adds no constraint to a whole-file Add.
            continue
        if line == _NO_NEWLINE and hunk and hunk.lines:
            if hunk.lines[-1][0] != "-":
                hunk.no_newline = True
            continue
        if current is None:
            if not line.strip():
                continue
            raise _PatchError(
                "invalid_patch",
                template="unknown_marker" if line.startswith("***") else "before_header",
                line=number,
                text=_clip(line),
            )
        if current.action in {"move", "delete"}:
            if not line.strip():
                continue
            raise _PatchError(
                "invalid_patch",
                template="no_body",
                line=number,
                action=current.action.capitalize(),
                text=_clip(line),
            )
        if line.startswith("***"):
            raise _PatchError(
                "invalid_patch", template="unknown_marker", line=number, text=_clip(line)
            )
        if hunk is None:
            hunk = _Hunk()
            current.hunks.append(hunk)
        if hunk.eof or hunk.no_newline:
            raise _PatchError(
                "invalid_patch",
                template="after_eof",
                line=number,
                text=_clip(line),
                marker=_NO_NEWLINE if hunk.no_newline else "*** End of File",
            )
        if current.action == "add":
            if line.startswith("@@"):
                raise _PatchError(
                    "invalid_patch", template="invalid_add_line", line=number, text=_clip(line)
                )
            if line.startswith("-") and current.minus_line is None:
                current.minus_line = (number, _clip(line))
            # Add has no context lines: a missing + means literal file content.
            # Keep all whitespace; interpreting one space as a diff prefix would
            # silently change indentation in otherwise recognizable creations.
            prefix, text = "+", line[1:] if line.startswith("+") else line
        elif line and line[0] in " +-":
            prefix, text = line[0], line[1:]
        else:
            prefix, text = " ", line
            hunk.bare.append(len(hunk.lines))
        hunk.lines.append((prefix, text))
    for operation in operations:
        for number, each in enumerate(operation.hunks, 1):
            if operation.action == "update" and len(operation.hunks) > 1:
                each.hunk_number = number
            _read_added_blank_lines(each)
    return operations


def _read_added_blank_lines(hunk: _Hunk) -> None:
    """Read empty lines between + lines, beyond the unchanged and removed lines, as added.

    Such a line is a blank line of the added block written without its + (Sessions
    2026-10: about 45 lines, none meant as unchanged). Read as unchanged, it would
    match a blank line beside the unchanged lines and so move that blank line of the
    file into the block. Between unchanged lines, an empty line stays unchanged.
    """
    lines = hunk.lines
    old = [i for i, (prefix, text) in enumerate(lines) if prefix in " -" and text.strip()]
    added = [
        i
        for i in hunk.bare
        if not lines[i][1].strip()
        and (not old or i < old[0] or i > old[-1])
        and _amid_additions(lines, i)
    ]
    for i in added:
        lines[i] = ("+", lines[i][1])
    hunk.bare = [i for i in hunk.bare if i not in added]


def _amid_additions(lines: list[tuple[str, str]], index: int) -> bool:
    """Whether only blank unchanged lines separate ``index`` from + lines on both sides."""

    def blank(i: int) -> bool:
        return lines[i][0] == " " and not lines[i][1].strip()

    before = index - 1
    while before >= 0 and blank(before):
        before -= 1
    after = index + 1
    while after < len(lines) and blank(after):
        after += 1
    return before >= 0 and after < len(lines) and lines[before][0] == lines[after][0] == "+"
