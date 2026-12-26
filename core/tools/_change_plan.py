"""Plan file contents and enforce the read guard on full replacements."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import TYPE_CHECKING

from core.chat.errors import ChatSessionError
from core.database.errors import DatabaseError
from core.providers.adapter import tool_result_text
from core.tools._edit_engine import apply_hunks, line_ending
from core.tools._patch_entries import _ABSENT, _Snapshot
from core.tools._patch_syntax import _EditRef, _Operation, _PatchError
from core.tools._read_text import add_line_numbers, plain_line_end
from core.tools._ssh_files import FileTarget
from core.tools.arguments import split_text_lines
from core.tools.file_state import FileReadState, StaleReason
from core.tools.model_names import model_tool_name
from core.tools.tools import JsonObject, ToolContext
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.tools._change_effects import ChangeBatch

_LOGGER = get_logger("tools.file_changes")

_BOM = b"\xef\xbb\xbf"

# The file holds changes of another writer this Session has not read: changed
# since its read, or merged over by one of its changes since (``record_change``).
_UNREAD_CHANGES = frozenset({StaleReason.MODIFIED, StaleReason.UNSEEN})

# A guard failure shows the whole current file when it is this small.
_GUARD_CONTENT_MAX_BYTES = 16 * 1024
_GUARD_CONTENT_MAX_LINES = 400
# The guard looks for the current content of a file up to this size in earlier
# Tool Results; no built-in Tool shows more text in one result.
_RECEIVED_MAX_BYTES = 64 * 1024
# Shorter content, such as ``true``, occurs in unrelated output by accident.
_RECEIVED_MIN_CHARACTERS = 20


def _require_editable_encoding(payload: bytes, path: object) -> None:
    for marks, encoding in (
        ((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"), "UTF-32"),
        ((b"\xff\xfe", b"\xfe\xff"), "UTF-16"),
    ):
        if payload.startswith(marks):
            raise _PatchError(
                "unsupported_encoding", template="bom_encoding", path=path, encoding=encoding
            )


def decode_text(payload: bytes, path: object) -> str:
    """Decode file bytes as UTF-8 text, refusing binary and other encodings."""
    _require_editable_encoding(payload, path)
    if b"\x00" in payload:
        raise _PatchError("binary_file", path=path)
    try:
        return payload.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise _PatchError("unsupported_encoding", path=path) from error


def _text(snapshot: _Snapshot) -> str | None:
    """Return a snapshot's text, or ``None`` for an absent, link, or non-text entry."""
    if snapshot.payload is None or snapshot.link is not None:
        return None
    try:
        return decode_text(snapshot.payload, "")
    except _PatchError:
        return None


def _is_empty(payload: bytes | None) -> bool:
    """Whether an existing file holds nothing a replacement could lose."""
    if payload is None:
        return False
    return not payload.removeprefix(_BOM).strip()


def _plan(
    operations: list[_Operation],
    paths: dict[str, FileTarget],
    before: dict[FileTarget, _Snapshot],
    change_ends: dict[FileTarget, int | None],
    failures: list[_PatchError] | None = None,
    unchanged: dict[_EditRef, str] | None = None,
) -> tuple[dict[FileTarget, _Snapshot], dict[FileTarget, list[str]]]:
    """Plan the operations' effects; each Update's change end goes into ``change_ends``.

    See ``apply_hunks`` for what a change end orders, and for ``failures``: with
    it, an Update's hunks that fail and creations over nonempty content are
    skipped and collected there. The identities of text replacements that changed
    nothing go to ``unchanged``, with why.
    """
    pending = before.copy()
    warnings: dict[FileTarget, list[str]] = {}
    for operation in operations:
        path = paths[operation.path]
        source = pending[path]
        payload = source.payload
        if operation.action == "add":
            if operation.creation is not None and source.exists and not _is_empty(payload):
                initially_empty = not before[path].exists or _is_empty(before[path].payload)
                error = _PatchError(
                    "file_exists",
                    path=path,
                    edit=operation.creation,
                    label=operation.creation.label,
                    details={"content_from_earlier_edit": True} if initially_empty else None,
                )
                if failures is None:
                    raise error
                failures.append(error)
                continue
            if operation.minus_line and source.exists and not _is_empty(payload):
                # Replacing content, a - line may be a removal meant for Update File.
                line, text = operation.minus_line
                raise _PatchError(
                    "invalid_patch", template="add_minus_line", path=path, line=line, text=text
                )
            content = "\n".join(t for h in operation.hunks for _, t in h.lines)
            ends = bool(operation.hunks) and not operation.hunks[-1].no_newline
            if operation.hunks and operation.keeps_final_break and not ends:
                ends = not payload or payload == _BOM or payload.endswith((b"\n", b"\r"))
            if ends:
                content += "\n"
            if source.payload is not None:
                content = content.replace(
                    "\n", line_ending(source.payload.decode("utf-8", "replace"))
                )
                if source.payload.startswith(_BOM):
                    content = "﻿" + content.removeprefix("﻿")
            elif operation.newline != "\n":
                content = content.replace("\n", operation.newline)
            payload = content.encode("utf-8")
            if b"\x00" in payload:
                raise _PatchError("binary_file", template="nul_text", path=path)
            pending[path] = _Snapshot(payload, None if source.link is not None else source.mode)
            continue
        if not source.exists:
            raise _PatchError("file_not_found", path=path)
        target = paths[operation.destination] if operation.destination else path
        if target != path and pending[target].exists:
            raise _PatchError("destination_exists", path=target)
        if operation.action == "delete":
            pending[path] = _ABSENT
            continue
        if payload is None:
            # Content paths resolve through links; a link here appeared concurrently.
            raise _PatchError("file_changed", path=path)
        if operation.action == "update":
            content = decode_text(payload, path)
            content, notes, change_ends[path] = apply_hunks(
                content,
                operation.hunks,
                path,
                change_ends.get(path),
                failures=failures,
                unchanged=unchanged,
            )
            warnings.setdefault(path, []).extend(notes)
            bom = _BOM if payload.startswith(_BOM) else b""
            payload = bom + content.encode("utf-8")
            if b"\x00" in payload:
                raise _PatchError("binary_file", template="nul_text", path=path)
        if target != path:
            pending[path] = _ABSENT
            warnings.setdefault(target, []).extend(warnings.pop(path, []))
        pending[target] = _Snapshot(payload, source.mode)
    return pending, warnings


def _staleness(
    state: FileReadState, context: ToolContext, path: FileTarget, snapshot: _Snapshot
) -> StaleReason | None:
    # Decide against the version being changed. A second stat could fail or
    # observe a different version and incorrectly authorize an overwrite.
    return state.check_stale(context.session_generation_id, path, observed=snapshot.stamp)


def _received_content(
    context: ToolContext, state: FileReadState, path: FileTarget, label: str, snapshot: _Snapshot
) -> bool:
    """Whether an earlier Tool Result already showed the Model the whole current content.

    A shell command or another Tool can show a file without a read stamp. This
    compares what the Model received, not the command: the content must stand in
    one result as whole consecutive lines, plain or numbered, and that call's
    arguments or result must name the file. After a read or change of the
    Session, only a call that started later counts: an older result can hold
    the same text again after another writer restored it.
    """
    text = _text(snapshot)
    if (
        context._received_results_hook is None
        or context.session_generation_id is None
        or text is None
        or len(snapshot.payload or b"") > _RECEIVED_MAX_BYTES
        or len("".join(text.split())) < _RECEIVED_MIN_CHARACTERS
    ):
        return False
    lines = [plain_line_end(line) for line in split_text_lines(text, keepends=True)]
    wanted = [
        "\n" + "".join(shown).rstrip("\n") + "\n"
        for shown in (
            lines,
            add_line_numbers(lines, 1),
            [f"{number:>6}\t{line}" for number, line in enumerate(lines, 1)],  # cat -n
        )
    ]
    # A link's own name and its target's name both name the file.
    names = "|".join({re.escape(name) for name in (path.name, re.split(r"[/\\]", label)[-1])})
    named = re.compile(rf"(?<![\w.-])(?:{names})(?![\w-]|\.\w)", re.IGNORECASE)
    try:
        for result in context._received_results_hook(
            state.recorded_at(context.session_generation_id, path)
        ):
            received = tool_result_text(result.content)
            shown = "\n" + received.replace("\r\n", "\n") + "\n"
            if any(content in shown for content in wanted) and (
                named.search(received)
                or any(
                    named.search(str(value)) for value in json.loads(result.arguments_json).values()
                )
            ):
                return True
    except (ChatSessionError, DatabaseError) as error:
        _LOGGER.warning("Could not read earlier Tool Results for a file guard: %s", error)
    return False


def _replacement_error(
    context: ToolContext,
    state: FileReadState,
    batch: ChangeBatch,
    path: FileTarget,
    snapshot: _Snapshot,
    observe: Callable[[FileTarget], _Snapshot],
) -> JsonObject | None:
    """Refuse a full replacement without a verified read, showing small files.

    The complete current content counts as a read for an identified Session.
    """
    original = snapshot.payload
    if original is None or _is_empty(original):
        return None
    _require_editable_encoding(original, path)
    reason = _staleness(state, context, path, snapshot)
    if reason is None:
        return None
    stamp = snapshot.stamp
    if stamp is not None and _received_content(context, state, path, batch.shown(path), snapshot):
        # Receiving the content is the read the guard asks for.
        state.record_stamp(context.session_generation_id, path, stamp)
        return None
    context.record_worked_paths(path)
    label = batch.shown(path)
    never = reason is StaleReason.NEVER_READ
    code = "file_not_read" if never else "file_modified_since_read"
    why = (
        "vBot cannot verify that this Session has read its current content"
        if never
        else "it changed after this Session last read it"
    )
    lead = f"{label} already exists and {why}, so it was not replaced."
    retry = f"resend only the replacement for {label}"
    text = _text(snapshot)
    lines = split_text_lines(text or "", keepends=True)
    result: JsonObject = {"code": code}
    if (
        text is not None
        and len(original) <= _GUARD_CONTENT_MAX_BYTES
        and len(lines) <= _GUARD_CONTENT_MAX_LINES
        and stamp is not None
        and observe(path) == snapshot
    ):
        state.record_tool_read(context, path, stamp)
        # A CRLF file shows plain line breaks, as read shows it.
        plain = [plain_line_end(line) for line in lines]
        result["content"] = "".join(add_line_numbers(plain, 1)).rstrip("\n")
    if context.session_generation_id is None:
        message = (
            f"{label} was not replaced. vBot cannot record a read for this call. "
            "Use a targeted change with the current text."
        )
    elif "content" in result:
        partial = batch.templates.get("partial_change", "change only the parts that need it")
        message = (
            f"{lead} Its current content follows and now counts as read: {retry}, or {partial}."
        )
    elif batch.offers("read"):
        read = model_tool_name("read")
        path_arg = json.dumps(label, ensure_ascii=False)
        message = f"{lead} Read it with {read}(path={path_arg}), then {retry}."
    else:
        message = (
            f"{lead} A full replacement needs read access. Use a targeted change with "
            "current text, or ask the user for access to the read Tool."
        )
    result["message"] = message
    return result
