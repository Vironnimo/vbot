"""Coordinated file changes: plan operations against current content and commit them.

``apply_patch``, ``edit`` and ``write`` turn their calls into ordered operations
(``_patch_syntax._Operation``). This module runs them: it resolves and locks the
paths, plans each step in memory (``_edit_engine.apply_hunks`` places text
changes), checks the read-before-write gate, writes atomically, verifies each
write, and collects what the Model and the user read about the call
(``file_reports``, the step outcomes in ``ChangeBatch.results``).

A step is the unit that is written at once. ``apply_patch`` runs each hunk,
Add, Delete and Move as its own step, so a failed step leaves the others
applied. ``edit`` runs its whole call as one step that writes the file once
(``one_write``): a text change that fails is skipped and reported, and the
others are written.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path

from core.chat.errors import ChatSessionError
from core.computers.ssh import SshOutcomeUnknown
from core.database.errors import DatabaseError
from core.permissions import PermissionBoundary, PermissionDenied
from core.providers.adapter import tool_result_text
from core.sessions import SessionAddress
from core.tools._edit_engine import (
    apply_hunks,
    line_ending,
    with_literal_readings,
)
from core.tools._line_diff import TextLineDiff
from core.tools._patch_entries import (
    _ABSENT,
    _entry_path,
    _observe_renamed,
    _rename_entry,
    _renames_entry,
    _resolve,
    _Snapshot,
    _snapshot,
)
from core.tools._patch_report import _FileReport, _StepResult, file_report, interrupted_result
from core.tools._patch_syntax import _EditRef, _Operation, _PatchError
from core.tools._path_suggestions import missing_file_message
from core.tools._read_text import add_line_numbers, plain_line_end
from core.tools._ssh_files import FileTarget, SshFile, SshFiles
from core.tools._swarm_references import wiki_page_call
from core.tools._tool_context import _local_path_text, _path_argument, uses_builtin_file_display
from core.tools.arguments import split_text_lines
from core.tools.change_tracker import ChangeTracker, uses_builtin_record_write
from core.tools.file_state import (
    FileReadState,
    StaleReason,
    atomic_write_bytes,
    os_error_reason,
)
from core.tools.model_names import model_tool_name
from core.tools.tools import JsonObject, ToolContext
from core.utils.file_status import is_file_strict
from core.utils.logging import get_logger
from core.utils.paths import display_path

_LOGGER = get_logger("tools.file_changes")

_BOM = b"\xef\xbb\xbf"
_WRITE_FAILED = "Could not change {path}: {reason}. Check this path before resending this change."
_WRITE_BUSY = (
    "Could not change {path}: {reason}. {path} is unchanged; send this change again after "
    "that program has finished, for example a running test or script."
)
_DEPENDENCY_FAILED = (
    "{where} was not tried because an earlier change to {path} in this patch did not "
    "complete. Resend it together with that change."
)
_MOVE_SKIPPED = (
    "{path} was not moved to {destination} because a change to it above failed; it keeps "
    "its name. Resend the move together with the failed change."
)
_UNCONFIRMED = (
    "{path} was written, but reading it back failed: {reason}. Check it before resending "
    "this change."
)
_PRECISE_RECOVERY = (
    "After an earlier failure in this file, this change needs lines that match the file "
    "exactly (up to whitespace)."
)
_STALE_WARNING = (
    "{path} changed after this Session last read it; the change used its current content."
)
_STALE_FAILURE = "{path} changed after this Session last read it; read it again before resending."
_FOLDER_PATH = 'it ends with "{separator}", so it names a folder, not a file. '
# Failures that mean the call's view of the file differs from its current content.
_MISMATCH_CODES = frozenset(
    {"text_not_found", "context_not_found", "ambiguous_match", "ambiguous_context"}
)
# The file holds changes of another writer this Session has not read: changed
# since its read, or merged over by one of its changes since (``record_change``).
_UNREAD_CHANGES = frozenset({StaleReason.MODIFIED, StaleReason.UNSEEN})
# An old_string not in the edited file is looked for in this many files the
# Session read or changed most recently, each read up to this size, and at most
# this many of the files that hold it are named. A shorter old_string occurs in
# unrelated files too often to say anything about the call.
_ELSEWHERE_FILES = 20
_ELSEWHERE_MAX_BYTES = 1024 * 1024
_ELSEWHERE_SHOWN = 3
_ELSEWHERE_MIN_CHARACTERS = 20
_ELSEWHERE = (
    "old_string occurs in {files}, which this Session read or changed; this call is for {path}."
)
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


@dataclass
class ChangeBatch:
    """One call's file changes: what it observed, changed and reports.

    ``templates`` replaces the wording of shared failure codes for the Tool that
    runs the call, keyed by template name (see ``_patch_syntax._MESSAGES``);
    ``already_applied`` words a step whose result the file already holds, and
    ``partial_change`` how to change part of a file the guard refused to replace.
    """

    shown: Callable[[FileTarget], str]
    cwd: Path | None
    templates: Mapping[str, str] = field(default_factory=dict)
    ssh: SshFiles | None = None
    # The Run's Permission Rules: a file's current text is shown only where they permit reading.
    permissions: PermissionBoundary = field(kw_only=True)
    # Whether the Model request offered a Tool (``ToolContext.offers``).
    offers: Callable[[str], bool] = field(default=lambda _name: False)
    # Actual observations and completed mutations only; never a speculative final plan.
    observed: dict[FileTarget, _Snapshot] = field(default_factory=dict)
    before: dict[FileTarget, _Snapshot] = field(default_factory=dict)
    after: dict[FileTarget, _Snapshot] = field(default_factory=dict)
    # Keep one text pair for the common single-file report. Multi-entry calls
    # do not retain line arrays for all the files they mutate.
    last_text_write: tuple[FileTarget, _Snapshot, _Snapshot, TextLineDiff] | None = None
    counts_tracker: ChangeTracker | None = None
    warnings: dict[FileTarget, list[str]] = field(default_factory=dict)
    blocked: set[FileTarget] = field(default_factory=set)
    failed_text: set[FileTarget] = field(default_factory=set)
    replaced: set[FileTarget] = field(default_factory=set)
    # Case-only renames keep one path key: (original spelling, current spelling).
    respelled: dict[FileTarget, tuple[FileTarget, FileTarget]] = field(default_factory=dict)
    # Completed moves and deletions in order, by shown path. A deletion has no destination.
    removals: list[tuple[str, str | None]] = field(default_factory=list)
    # Where the line holding the current Update's last completed change starts,
    # by file; a later hunk takes the first of several occurrences after it.
    change_ends: dict[FileTarget, int | None] = field(default_factory=dict)
    results: list[_StepResult] = field(default_factory=list)

    def error_text(self, error: _PatchError) -> str:
        """Render ``error`` with this call's path presentation and wording."""
        return error.text(self.shown, self.templates)


def change_batch(
    context: ToolContext, templates: Mapping[str, str] | None = None, *, ssh: SshFiles | None = None
) -> ChangeBatch:
    """Start the batch of one call, showing paths relative to its working directory."""
    cwd = None if ssh is not None else _call_cwd(context)

    def shown(path: FileTarget) -> str:
        if ssh is not None:
            return ssh.shown(path)
        assert cwd is not None and isinstance(path, Path)
        return display_path(path, cwd=cwd)

    return ChangeBatch(
        shown=shown,
        ssh=ssh,
        cwd=cwd,
        templates=templates or {},
        permissions=context.permissions,
        offers=context.offers,
    )


def _os_reason(error: OSError, batch: ChangeBatch, *, reading: bool = False) -> str:
    """Describe a file-system error by its reason and shown path, never an absolute one.

    ``reading`` says the error came from reading the file it names.
    """
    if batch.ssh is not None:
        return os_error_reason(error)
    path = Path(error.filename) if isinstance(error.filename, str) and error.filename else None
    reason = os_error_reason(error, reading=path if reading else None)
    if path is not None:
        return f"{batch.shown(path)}: {reason}"
    return reason


def _write_failure(path: FileTarget, error: OSError, batch: ChangeBatch) -> JsonObject:
    """Describe a failed write, delete or rename of the shown ``path``."""
    # Windows sharing and lock violations: another program holds the file open.
    held_open = getattr(error, "winerror", None) in {32, 33}
    reason = os_error_reason(error)
    if isinstance(path, Path) and isinstance(error, FileExistsError) and error.filename:
        obstruction = Path(error.filename)
        if obstruction in path.parents:
            reason = _os_reason(error, batch)
            try:
                parent_is_file = is_file_strict(obstruction)
            except OSError as check_error:
                reason = (
                    f"{batch.shown(obstruction)} could not be checked: "
                    f"{os_error_reason(check_error)}"
                )
            else:
                if parent_is_file:
                    reason = f"{batch.shown(obstruction)} is a file, not a directory"
    failure: JsonObject = {
        "code": "file_write_error",
        "message": (_WRITE_BUSY if held_open else _WRITE_FAILED).format(
            path=batch.shown(path), reason=reason
        ),
    }
    attempts = getattr(error, "attempts_made", None)
    if attempts is not None:
        failure.update(retryable=True, attempts_made=attempts)
    return failure


def _error_data(error: _PatchError | OSError | PermissionDenied, batch: ChangeBatch) -> JsonObject:
    if isinstance(error, PermissionDenied):
        return {
            "code": "permission_denied",
            "message": error.refusal.message(outcome="This change was not applied"),
            "retryable": error.refusal.retryable,
        }
    if not isinstance(error, _PatchError):
        reason = _os_reason(error, batch, reading=True)
        return {"code": "file_read_error", "message": f"Could not read {reason}."}
    data: JsonObject = {"code": error.code, "message": batch.error_text(error), **error.details}
    path = error.values.get("path")
    if isinstance(path, (Path, SshFile)):
        data["path_label"] = batch.shown(path)
        data["can_read"] = batch.offers("read")
        if isinstance(path, Path) and batch.cwd is not None and error.code == "file_not_found":
            page = wiki_page_call(path, batch.cwd, batch.offers, change=True)
            data["message"] = missing_file_message(
                path,
                batch.cwd,
                permissions=batch.permissions,
                elsewhere=page,
                can_read=batch.offers("read"),
            )
    label = error.values.get("label")
    if isinstance(label, str) and label:
        data["label"] = label
    return data


def _staleness(
    state: FileReadState, context: ToolContext, path: FileTarget, snapshot: _Snapshot
) -> StaleReason | None:
    # Decide against the version being changed. A second stat could fail or
    # observe a different version and incorrectly authorize an overwrite.
    return state.check_stale(context.session_generation_id, path, observed=snapshot.stamp)


def _commit(
    context: ToolContext,
    state: FileReadState,
    batch: ChangeBatch,
    before: dict[FileTarget, _Snapshot],
    pending: dict[FileTarget, _Snapshot],
    warnings: dict[FileTarget, list[str]],
    *,
    moved_unseen: bool = False,
) -> tuple[list[str], JsonObject | None]:
    completed: list[str] = []
    expected = before.copy()
    context.record_worked_paths(*pending)

    def check_expected() -> None:
        for checked, snapshot in expected.items():
            if _snapshot(checked) != snapshot:
                raise _PatchError("file_changed", path=checked)

    changed = [path for path in pending if pending[path] != before[path]]
    # A move first materializes its destination; a failure never silently loses its source.
    for path in sorted(changed, key=lambda p: not pending[p].exists):
        target = pending[path]
        try:
            check_expected()
            stale = _staleness(state, context, path, before[path]) is StaleReason.MODIFIED
            if target.payload is None:
                path.unlink()
            elif isinstance(path, SshFile):
                path.install(
                    target.payload,
                    target.mode,
                    replacing=before[path].exists,
                    before_replace=check_expected,
                )
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(
                    path, target.payload, mode=target.mode, before_replace=check_expected
                )
        except SshOutcomeUnknown:
            raise
        except (OSError, _PatchError) as error:
            batch.blocked.update(before)
            if isinstance(error, _PatchError):
                return completed, _error_data(error, batch)
            return completed, _write_failure(path, error, batch)
        batch.before.setdefault(path, before[path])
        batch.after[path] = batch.observed[path] = target
        completed.append(batch.shown(path))
        notes = batch.warnings.setdefault(path, [])
        notes.extend(warnings.get(path, []))
        if stale:
            notes.append(_STALE_WARNING.format(path=batch.shown(path)))
        if context.change_tracker is not None and before[path].link is None:
            try:
                old = decode_text(before[path].payload or b"", path)
                new = decode_text(target.payload or b"", path)
            except _PatchError:
                pass
            else:
                tracker = context.change_tracker
                record = tracker.record_write
                run_key = (
                    SessionAddress(context.project_id, context.agent_id, context.session_id),
                    context.run_id,
                )
                if uses_builtin_record_write(tracker, record):
                    diff = TextLineDiff(old, new)
                    batch.last_text_write = (
                        (path, before[path], target, diff) if len(batch.before) == 1 else None
                    )
                    ChangeTracker._record_write(
                        tracker,
                        run_key,
                        path,
                        old,
                        new,
                        line_diff=diff,
                        new_entry=not before[path].exists,
                    )
                    batch.counts_tracker = tracker
                else:
                    batch.counts_tracker = None
                    record(run_key, path, before=old, after=new)
        # Record the completed write before observing it: an observation failure must
        # not report that nothing happened or invite a blind replay.
        try:
            actual = _snapshot(path)
        except SshOutcomeUnknown:
            raise
        except (OSError, _PatchError) as error:
            batch.blocked.update(before)
            if isinstance(error, _PatchError):
                return completed, _error_data(error, batch)
            reason = os_error_reason(error, reading=path if isinstance(path, Path) else None)
            return completed, {
                "code": "file_read_error",
                "message": _UNCONFIRMED.format(path=batch.shown(path), reason=reason),
            }
        mode_changed = target.mode is not None and target.mode != actual.mode
        if (
            mode_changed
            and isinstance(path, SshFile)
            and path.files.directory.platform == "windows"
        ):
            # Windows OpenSSH synthesizes POSIX permissions from native attributes.
            # Of those bits only the owner's write bit represents the read-only flag.
            mode_changed = (
                target.mode is not None
                and actual.mode is not None
                and bool((target.mode ^ actual.mode) & stat.S_IWUSR)
            )
        if actual.payload != target.payload or actual.link != target.link or mode_changed:
            batch.blocked.update(before)
            return completed, _error_data(_PatchError("file_changed", path=path), batch)
        pending[path] = expected[path] = batch.after[path] = batch.observed[path] = actual
        if actual.payload is not None:
            state.record_change(
                context.session_generation_id, path, actual.stamp, merged=stale or moved_unseen
            )
    for path in before:
        batch.observed[path] = pending[path]
        if path not in changed and pending[path].payload is not None:
            # A file left as it was shows the Session no more than it had read.
            unread = _staleness(state, context, path, before[path]) is StaleReason.MODIFIED
            state.record_change(
                context.session_generation_id,
                path,
                before[path].stamp,
                merged=unread or moved_unseen,
            )
    return completed, None


def _rename(
    context: ToolContext,
    state: FileReadState,
    batch: ChangeBatch,
    source: FileTarget,
    destination: FileTarget,
    before: dict[FileTarget, _Snapshot],
) -> tuple[list[str], JsonObject | None]:
    """Move a link itself, or respell a file name, as one directory-entry rename."""
    snapshot = before[source]
    context.record_worked_paths(source, destination)
    unread = _staleness(state, context, source, before[source]) in _UNREAD_CHANGES
    try:
        _rename_entry(source, destination, before)
    except SshOutcomeUnknown:
        raise
    except OSError as error:
        batch.blocked.update(before)
        failed_path = source
        if error.filename and Path(error.filename) in destination.parents:
            failed_path = destination
        return [], _write_failure(failed_path, error, batch)
    completed = [batch.shown(destination)]
    batch.before.setdefault(source, snapshot)
    if destination == source:
        origin = batch.respelled.get(source, (source, destination))[0]
        batch.respelled[source] = (origin, destination)
    else:
        completed.append(batch.shown(source))
        batch.before.setdefault(destination, before[destination])
        batch.after[source] = batch.observed[source] = _ABSENT
    # Record the completed rename before observing it, like completed writes.
    batch.after[destination] = batch.observed[destination] = snapshot
    tracker = context.change_tracker
    if tracker is not None and (text := _text(snapshot)) is not None:
        # A case-only move changes two path spellings even when their Path keys compare equal.
        run_key = (
            SessionAddress(context.project_id, context.agent_id, context.session_id),
            context.run_id,
        )
        tracker.record_write(run_key, source, before=text, after="")
        if source == destination and uses_builtin_record_write(tracker, tracker.record_write):
            ChangeTracker._record_write(
                tracker, run_key, destination, before="", after=text, new_entry=True
            )
        else:
            tracker.record_write(run_key, destination, before="", after=text)
    try:
        actual = _observe_renamed(destination, snapshot)
    except (OSError, _PatchError) as error:
        batch.blocked.update({source, destination})
        return completed, _error_data(error, batch)
    batch.after[destination] = batch.observed[destination] = actual
    if actual.payload is not None:
        state.record_change(context.session_generation_id, destination, actual.stamp, merged=unread)
    return completed, None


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


def _guard_failure(
    context: ToolContext,
    state: FileReadState,
    batch: ChangeBatch,
    reason: StaleReason,
    path: FileTarget,
    snapshot: _Snapshot,
) -> JsonObject:
    """Refuse a full replacement without a verified read, showing small files.

    The complete current content counts as a read for an identified Session.
    """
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
    payload = snapshot.payload or b""
    lines = split_text_lines(text or "", keepends=True)
    result: JsonObject = {"code": code}
    if (
        text is not None
        and len(payload) <= _GUARD_CONTENT_MAX_BYTES
        and len(lines) <= _GUARD_CONTENT_MAX_LINES
        and (stamp := snapshot.stamp) is not None
        and _snapshot(path) == snapshot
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


def _elsewhere(
    context: ToolContext,
    state: FileReadState,
    batch: ChangeBatch,
    source: FileTarget,
    error: _PatchError,
    operations: list[_Operation],
) -> str | None:
    """Name the Session's other recent files that hold a missing ``old_string`` as sent.

    An edit meant for another file the Session works on fails as not found;
    naming that file says why. The change is never applied there.
    """
    if isinstance(source, SshFile) or error.code != "text_not_found":
        return None
    hunks = [
        hunk
        for operation in operations
        for hunk in operation.hunks
        if hunk.edit == error.edit and hunk.replacement is not None
    ]
    if len(hunks) != 1 or hunks[0].replacement is None:
        return None
    old = hunks[0].replacement.old.replace("\r\n", "\n")
    if len("".join(old.split())) < _ELSEWHERE_MIN_CHARACTERS:
        return None
    holding: list[str] = []
    for path in state.recent_files(context.session_generation_id, _ELSEWHERE_FILES + 1):
        if path == source or batch.permissions.check_path(path, "read") is not None:
            continue
        try:
            if path.stat().st_size > _ELSEWHERE_MAX_BYTES:
                continue
            text = path.read_bytes().decode("utf-8")
        except OSError, UnicodeDecodeError:
            continue
        if old in text.replace("\r\n", "\n"):
            holding.append(batch.shown(path))
    if not holding:
        return None
    files = ", ".join(holding[:_ELSEWHERE_SHOWN])
    if len(holding) > _ELSEWHERE_SHOWN:
        files += f" and {len(holding) - _ELSEWHERE_SHOWN} more"
    return _ELSEWHERE.format(files=files, path=batch.shown(source))


def _skipped_changes(
    context: ToolContext,
    state: FileReadState,
    batch: ChangeBatch,
    source: FileTarget,
    snapshot: _Snapshot,
    failures: list[_PatchError],
    operations: list[_Operation],
) -> dict[_EditRef, JsonObject]:
    """Describe the text changes a one-write step skipped, in order.

    The first mismatch says once that the file changed since its read; an
    ``old_string`` found only in other files of the Session names them.
    """
    skipped: dict[_EditRef, JsonObject] = {}
    for error in failures:
        assert error.edit is not None
        data = _error_data(error, batch)
        skipped[error.edit] = data
        elsewhere = _elsewhere(context, state, batch, source, error, operations)
        if elsewhere:
            data["message"] += " " + elsewhere
    mismatch = next((data for data in skipped.values() if data["code"] in _MISMATCH_CODES), None)
    if mismatch and _staleness(state, context, source, snapshot) in _UNREAD_CHANGES:
        mismatch["message"] += " " + _STALE_FAILURE.format(path=batch.shown(source))
    return skipped


def _run_step(
    context: ToolContext,
    state: FileReadState,
    batch: ChangeBatch,
    operations: list[_Operation],
    paths: dict[str, FileTarget],
    outcome: _StepResult,
    *,
    one_write: bool = False,
) -> None:
    """Plan and commit ``operations`` as one step: all of their changes, or none.

    With ``one_write``, a text change that fails is skipped and the others are
    written; the skipped ones go to ``outcome.failures``. When nothing is
    left to write, the step fails with them. The identities of text replacements
    that changed nothing go to ``outcome.unchanged``, each with the reason
    when its new text already stood in the file (``apply_hunks``).
    """
    first = operations[0]
    resolved = set(paths.values())
    source = paths[first.path]
    if resolved & batch.blocked:
        outcome.fail(
            {
                "code": "previous_operation_failed",
                "message": _DEPENDENCY_FAILED.format(where=outcome.where, path=batch.shown(source)),
            },
            status="skipped",
        )
        return
    adds = any(operation.action == "add" for operation in operations)
    moving = len(operations) == 1 and first.destination is not None
    before: dict[FileTarget, _Snapshot] = {}
    try:
        before = {path: _snapshot(path) for path in resolved}
        for path, snapshot in before.items():
            if path in batch.observed and snapshot != batch.observed[path]:
                batch.blocked.update(resolved)
                raise _PatchError("file_changed", path=path)
        destination = paths[first.destination] if moving and first.destination else None
        if destination is not None and _renames_entry(source, destination, before[source]):
            completed, failure = _rename(context, state, batch, source, destination, before)
        else:
            if source in batch.failed_text:
                operations = [
                    replace(op, hunks=[replace(h, precise_only=True) for h in op.hunks])
                    for op in operations
                ]
            change_ends = dict(batch.change_ends)
            failures: list[_PatchError] | None = [] if one_write else None
            pending, warnings = _plan(
                operations,
                paths,
                before,
                change_ends,
                failures,
                outcome.unchanged if one_write else None,
            )
            skipped = _skipped_changes(
                context, state, batch, source, before[source], failures or [], operations
            )
            if skipped:
                # A refused creation neither replaces the file nor requires a
                # read stamp for the ordinary text edits that still apply.
                adds = any(op.action == "add" and op.creation not in skipped for op in operations)
            if skipped and pending == before:
                # Every change failed or left the text as it was: nothing to write.
                outcome.failures = skipped
                outcome.fail(next(iter(skipped.values())))
                return
            original = before[source].payload
            if (
                adds
                and original is not None
                and pending[source] != before[source]
                and not _is_empty(original)
            ):
                _require_editable_encoding(original, source)
                stale = _staleness(state, context, source, before[source])
                stamp = before[source].stamp
                if (
                    stale is not None
                    and stamp is not None
                    and _received_content(
                        context, state, source, batch.shown(source), before[source]
                    )
                ):
                    # Receiving the content is the read the guard asks for.
                    state.record_stamp(context.session_generation_id, source, stamp)
                    stale = None
                if stale is not None:
                    error = _guard_failure(context, state, batch, stale, source, before[source])
                    outcome.fail(error)
                    batch.blocked.update(resolved)
                    return
            for path in resolved:
                if _snapshot(path) != before[path]:
                    batch.blocked.update(resolved)
                    raise _PatchError("file_changed", path=path)
            # Moving the file does not show the content a previous change merged over.
            moved_unseen = (
                moving and _staleness(state, context, source, before[source]) in _UNREAD_CHANGES
            )
            completed, failure = _commit(
                context, state, batch, before, pending, warnings, moved_unseen=moved_unseen
            )
            if not failure:
                batch.change_ends.update(change_ends)
            if skipped and (not failure or completed):
                # Even an unconfirmed write excluded these failed edits.
                outcome.failures = skipped
        if adds and completed:
            batch.replaced.add(source)
        elif moving and first.destination and source in batch.replaced:
            batch.replaced.add(paths[first.destination])
        if (
            first.action == "move"
            and destination is not None
            and completed
            and (source == destination or batch.shown(source) in completed)
        ):
            batch.removals.append((batch.shown(source), batch.shown(destination)))
        elif first.action == "delete" and completed:
            batch.removals.append((batch.shown(source), None))
        if failure:
            if completed:
                failure["completed_paths"] = completed
                failure["pending_paths"] = [
                    batch.shown(p) for p in resolved if batch.shown(p) not in completed
                ]
            outcome.fail(failure, status="partial" if completed else "failed")
            return
        if completed:
            outcome.status = "applied"
        elif all(
            op.action == "update" and all(h.is_identity() for h in op.hunks) for op in operations
        ):
            outcome.status = "unchanged"
        else:
            outcome.status = "already_applied"
            if "already_applied" in batch.templates:
                outcome.note = batch.templates["already_applied"].format(where=outcome.where)
    except SshOutcomeUnknown:
        raise
    except (OSError, _PatchError) as error:
        outcome.fail(_error_data(error, batch))
        if (
            source in batch.failed_text
            and isinstance(error, _PatchError)
            and error.code == "text_not_found"
        ):
            outcome.error["message"] += " " + _PRECISE_RECOVERY
        if isinstance(error, _PatchError):
            elsewhere = _elsewhere(context, state, batch, source, error, operations)
            if elsewhere:
                outcome.error["message"] += " " + elsewhere
        if (
            isinstance(error, _PatchError)
            and error.code in _MISMATCH_CODES
            and source in before
            and _staleness(state, context, source, before[source]) in _UNREAD_CHANGES
        ):
            outcome.error["message"] += " " + _STALE_FAILURE.format(path=batch.shown(source))
    if outcome.status == "failed":
        if any(op.action in {"add", "move"} or op.destination for op in operations):
            batch.blocked.update(resolved)
        else:
            batch.failed_text.add(source)
            # A failed hunk's target keeps its old lines, so the earlier change no
            # longer tells which occurrence a later hunk means.
            batch.change_ends.pop(source, None)


def _folder_problem(name: str, *, ssh: SshFiles | None, creating: bool) -> str | None:
    """Keep the folder intent that constructing a Path would discard."""
    windows = ssh.directory.platform == "windows" if ssh else os.name == "nt"
    text = str(_path_argument(name, windows=windows))
    if ssh is None:
        text = _local_path_text(text, windows=windows) or text
    separators = "/\\" if windows else "/"
    suffix = text[-2:] if text.endswith(".") else text[-1:]
    if not suffix or suffix[0] not in separators:
        return None
    reason = _FOLDER_PATH.format(separator=suffix)
    if creating:
        return (
            reason + f'Add the file name after "{text}"; missing folders are created with the file'
        )
    return reason + "Send the path of the file to change"


def _steps(operation: _Operation) -> list[_Operation]:
    """Split one patch operation into its steps: each hunk, then a move."""
    if operation.action != "update":
        return [operation]
    steps = [replace(operation, destination=None, hunks=[h]) for h in operation.hunks]
    if operation.destination:
        steps.append(_Operation("move", operation.path, operation.destination))
    return steps


def _same_entry(context: ToolContext, left: str, right: str, batch: ChangeBatch) -> bool:
    """Compare the entries named by adjacent Delete and Add without following a final link."""
    if left == right:
        return True
    try:
        source = _resolve(context, left, access="write", follow_final_link=False, ssh=batch.ssh)
        target = _resolve(context, right, access="write", follow_final_link=False, ssh=batch.ssh)
        if (
            isinstance(source, Path)
            and isinstance(target, Path)
            and source == target
            and str(source) != str(target)
        ):
            try:
                return os.path.samestat(source.lstat(), target.lstat())
            except FileNotFoundError:
                return False
        return source == target
    except _PatchError, PermissionDenied, OSError:
        # An unusable spelling has its own recorded resolution failure.
        return False


def _move_destination_error(
    context: ToolContext,
    batch: ChangeBatch,
    source_name: str,
    target_name: str,
    locked: set[FileTarget],
    overlaps: set[FileTarget],
) -> JsonObject | None:
    """Refuse an unusable move destination before any hunk changes the source."""
    try:
        target = _current_path(
            context, target_name, entry=True, destination=True, locked=locked, ssh=batch.ssh
        )
        if target in overlaps:
            raise _PatchError("overlapping_paths", path=target)
        source = _current_path(
            context, source_name, entry=True, destination=False, locked=locked, ssh=batch.ssh
        )
        if isinstance(target, SshFile):
            if target == source:
                return None
            target.info(follow_links=False)
        else:
            info = target.lstat()
            if (
                isinstance(source, Path)
                and source == target
                and os.path.samestat(source.lstat(), info)
            ):
                return None
        raise _PatchError("destination_exists", path=target)
    except FileNotFoundError:
        return None
    except SshOutcomeUnknown:
        raise
    except (_PatchError, OSError, PermissionDenied) as error:
        return _error_data(error, batch)


def run_operations(
    context: ToolContext,
    state: FileReadState,
    batch: ChangeBatch,
    operations: list[_Operation],
    *,
    one_write: bool = False,
) -> JsonObject | None:
    """Apply ``operations`` in order under their path locks; outcomes go to ``batch.results``.

    Each hunk, Add, Delete and Move is its own step, so the steps that succeed
    stay applied when another fails. With ``one_write``, all ``operations`` form
    one step that writes once: its text changes that fail are skipped (see
    ``_run_step``), while any other failure, such as a missing file, writes
    nothing.
    """
    if context.secret_literals:
        for operation in operations:
            if operation.action == "update":
                operation.hunks = with_literal_readings(operation.hunks, context.secret_literals)
    resolved: dict[str, FileTarget] = {}
    resolution_errors: dict[str, JsonObject] = {}
    for operation in operations:
        for name in (operation.path, operation.destination):
            if name is not None and name not in resolved and name not in resolution_errors:
                try:
                    resolved[name] = _resolve(context, name, access="write", ssh=batch.ssh)
                    folder = _folder_problem(
                        name,
                        ssh=batch.ssh,
                        creating=operation.action == "add" or name == operation.destination,
                    )
                    if folder:
                        raise _PatchError("invalid_path", path=name, reason=folder)
                except _PatchError as error:
                    resolution_errors[name] = _error_data(error, batch)
    # Delete and Move act on the named entry: a final link itself, not its target.
    entries: dict[tuple[str, bool], FileTarget] = {}
    for operation in operations:
        if operation.action in {"delete", "move"} or operation.destination:
            roles = [(operation.path, False), (operation.destination, True)]
            for name, is_destination in roles:
                if name in resolved and (name, is_destination) not in entries:
                    try:
                        entries[name, is_destination] = _entry_path(
                            context, name, resolved[name], destination=is_destination, ssh=batch.ssh
                        )
                    except _PatchError as error:
                        resolution_errors[name] = _error_data(error, batch)
    # Every path a step can reach once earlier steps deleted, moved or replaced a link:
    # the named entry itself, or a moved link's target under its new name.
    all_paths = set(resolved.values()) | set(entries.values())
    # A refused folder spelling is not also a request to create a file there.
    targets = {path for name, path in resolved.items() if name not in resolution_errors}
    targets.update(path for (name, _), path in entries.items() if name not in resolution_errors)
    overlaps: set[FileTarget] = set()
    for target in targets:
        for parent in target.parents:
            if parent in targets:
                overlaps.update((parent, target))
    groups = [operations] if one_write else [[operation] for operation in operations]
    with ExitStack() as locks:
        # Order by the same platform path identity used by FileReadState locks.
        for path in sorted(all_paths):
            locks.enter_context(state.lock_path(path))
        paired = 0
        for number, group in enumerate(groups, 1):
            if number == paired:
                continue
            if not one_write and group[0].action == "delete" and number < len(groups):
                added = groups[number][0]
                if added.action == "add" and _same_entry(context, group[0].path, added.path, batch):
                    # A malformed Delete spelling must not turn into a valid Add.
                    if group[0].path not in resolution_errors:
                        group = [replace(added, replace_entry=True)]
                    paired = number + 1
            # Occurrences are ordered by earlier changes of the same Update only.
            batch.change_ends.clear()
            op = group[0]
            if op.destination:
                # A known move failure invalidates this compound operation before its first edit.
                error_data = resolution_errors.get(op.path) or resolution_errors.get(op.destination)
                if not error_data and op.action == "update" and op.hunks:
                    error_data = _move_destination_error(
                        context, batch, op.path, op.destination, all_paths, overlaps
                    )
                if error_data:
                    for name in (op.path, op.destination):
                        if name in resolved:
                            batch.blocked.add(resolved[name])
                        entry = entries.get((name, name == op.destination))
                        if entry is not None:
                            batch.blocked.add(entry)
                    outcome = _StepResult(op.action, op.path, op.path, op.edits())
                    outcome.fail(error_data)
                    batch.results.append(outcome)
                    continue
            steps = [group] if one_write else [[step] for step in _steps(group[0])]
            operation_failed = False
            for step in steps:
                first = step[0]
                names = list(
                    dict.fromkeys(
                        n for op in step for n in (op.path, op.destination) if n is not None
                    )
                )
                paths: dict[str, FileTarget] = {}
                step_error: JsonObject | None = None
                for name in names:
                    if name in resolution_errors:
                        continue
                    try:
                        paths[name] = _current_path(
                            context,
                            name,
                            entry=first.action in {"delete", "move"} or first.replace_entry,
                            destination=name == first.destination,
                            locked=all_paths,
                            ssh=batch.ssh,
                        )
                    except (_PatchError, PermissionDenied) as error:
                        step_error = step_error or _error_data(error, batch)
                label = batch.shown(paths[first.path]) if first.path in paths else first.path
                hunk_label = (
                    first.hunks[0].label if not one_write and first.action == "update" else ""
                )
                outcome = _StepResult(
                    step[-1].action,
                    label,
                    f"{label}, {hunk_label}" if hunk_label else label,
                    tuple(edit for operation in step for edit in operation.edits()),
                )
                batch.results.append(outcome)
                entry_error = next(
                    (resolution_errors[n] for n in names if n in resolution_errors), step_error
                )
                overlap = next((p for p in paths.values() if p in overlaps), None)
                if overlap is not None:
                    entry_error = _error_data(_PatchError("overlapping_paths", path=overlap), batch)
                if entry_error:
                    if first.action in {"add", "move"}:
                        batch.blocked.update(resolved[name] for name in names if name in resolved)
                    outcome.fail(entry_error)
                elif operation_failed and first.action == "move":
                    # The file keeps its name, so the failed change can be resent as it was.
                    batch.blocked.update(paths.values())
                    destination = paths.get(str(first.destination))
                    message = _MOVE_SKIPPED.format(
                        path=label,
                        destination=batch.shown(destination) if destination else first.destination,
                    )
                    outcome.fail(
                        {"code": "previous_operation_failed", "message": message},
                        status="skipped",
                    )
                else:
                    try:
                        _run_step(context, state, batch, step, paths, outcome, one_write=one_write)
                    except SshOutcomeUnknown:
                        labels = [batch.shown(paths[name]) for name in names]
                        return interrupted_result(
                            context, file_reports(context, batch), labels, batch.results[:-1]
                        )
                operation_failed |= outcome.failed
    return None


def _current_path(
    context: ToolContext,
    name: str,
    *,
    entry: bool,
    destination: bool,
    locked: set[FileTarget],
    ssh: SshFiles | None,
) -> FileTarget:
    """Resolve ``name`` as the filesystem stands now, after the patch's earlier steps.

    A Delete or Move earlier in the patch can remove or rename a link, so a later
    Add at that name creates a file there instead of writing to the old target.
    """
    path = _resolve(context, name, access="write", ssh=ssh)
    if entry:
        path = _entry_path(context, name, path, destination=destination, ssh=ssh)
    if path not in locked:
        raise _PatchError("path_redirected", path=name)
    return path


def _file_effects(batch: ChangeBatch) -> list[tuple[FileTarget, _Snapshot, _Snapshot]]:
    """Return net per-entry effects; a case-only rename reads like any other move."""
    effects = []
    for path, before in batch.before.items():
        after = batch.after[path]
        origin, current = batch.respelled.get(path, (path, path))
        if origin.name == current.name:
            effects.append((path, before, after))
        else:
            effects += [(current, _ABSENT, after), (origin, before, _ABSENT)]
    return effects


def _move_pairs(removals: list[tuple[str, str | None]]) -> dict[str, str]:
    """Follow original entries in execution order, even when a path is reused."""
    origins: dict[str, str | None] = {}
    for source, destination in removals:
        origin = origins.get(source, source)
        # A new file at this name cannot move the same original a second time.
        origins[source] = None
        if destination is not None:
            origins[destination] = origin
    return {
        origin: path for path, origin in origins.items() if origin is not None and path != origin
    }


def file_reports(
    context: ToolContext, batch: ChangeBatch, *, edits: int | None = None
) -> list[_FileReport]:
    """Report each changed file's net effect, and record its diff for the user's display.

    The display also counts the ``edits`` applied, when given, and the changed
    files when there are several.
    """
    effects = [effect for effect in _file_effects(batch) if effect[1] != effect[2]]
    by_label = {batch.shown(path): (path, before, after) for path, before, after in effects}
    # A completed move reads as one entry: its source deletion plus destination addition.
    pairs = {
        source: destination
        for source, destination in _move_pairs(batch.removals).items()
        if source in by_label
        and by_label[source][1].exists
        and destination in by_label
        and by_label[destination][2].exists
    }
    destinations = set(pairs.values())
    entries: list[tuple[FileTarget, str, str, _Snapshot, _Snapshot, str | None]] = []
    for path, before, after in effects:
        label = batch.shown(path)
        # Consume only the side of each path already accounted for by a move.
        # Its other side can belong to a separate creation, deletion or move.
        if label in pairs:
            moved_to = pairs[label]
            target, _, final = by_label[moved_to]
            entries.append((target, label, "moved", before, final, moved_to))
            before = _ABSENT
        if label in destinations:
            after = _ABSENT
        if before == after:
            continue
        if not before.exists:
            kind = "created"
        elif not after.exists:
            kind = "deleted"
        elif path in batch.replaced:
            kind = "replaced"
        else:
            kind = "updated"
        entries.append((path, label, kind, before, after, None))
    reports: list[_FileReport] = []
    added = removed = 0
    for path, label, kind, before, after, destination in entries:
        cached = batch.last_text_write
        if cached is not None and (path, before, after) == cached[:3]:
            diff = cached[3]
            before_text = diff.before.text if before.exists else None
            after_text = diff.after.text if after.exists else None
        else:
            before_text, after_text = _text(before), _text(after)
            diff = TextLineDiff(before_text or "", after_text or "")
        report = file_report(
            path,
            label,
            kind,
            before_text,
            after_text,
            destination=destination,
            mask=context._mask_output_text,
            change=diff,
            programmatic=context.programmatic,
        )
        display = context.add_display_file_change
        if uses_builtin_file_display(context, display):
            change = ToolContext._add_display_file_change(
                context,
                label,
                kind,
                before_text,
                after_text,
                destination=destination,
                line_diff=diff,
            )
        else:
            change = display(label, kind, before_text, after_text, destination=destination)
        tracker = batch.counts_tracker
        if tracker is not None and kind != "moved" and not change.get("binary"):
            ChangeTracker.reuse_counts(
                tracker,
                (
                    SessionAddress(context.project_id, context.agent_id, context.session_id),
                    context.run_id,
                ),
                path,
                diff.before.text,
                diff.after.text,
                diff.counts,
            )
        added += change["added"]
        removed += change["removed"]
        if after.exists:
            report.notes[:0] = batch.warnings.get(path, [])
        reports.append(report)
    if entries:
        context.add_display_line_changes(added=added, removed=removed)
        if edits:
            context.add_display_count(edits, "edits")
        if len(entries) > 1:
            context.add_display_count(len(entries), "files")
    return reports


def cancelled_paths(batch: ChangeBatch) -> list[str]:
    """Return unchanged paths, omitting temporary names used during moves."""
    moved = {name for src, dst in batch.removals if dst is not None for name in (src, dst)}
    effects = _file_effects(batch)
    cancelled = [
        batch.shown(path)
        for path, before, after in effects
        if before == after and (before.exists or batch.shown(path) not in moved)
    ]
    # A patch can create, move and delete a file, leaving only temporary names.
    if not cancelled and effects and all(before == after for _, before, after in effects):
        return [batch.shown(effects[0][0])]
    return cancelled


def _call_cwd(context: ToolContext) -> Path:
    try:
        return context.effective_cwd.resolve()
    except OSError, RuntimeError:
        return context.effective_cwd


__all__ = [
    "ChangeBatch",
    "cancelled_paths",
    "change_batch",
    "decode_text",
    "file_reports",
    "run_operations",
]
