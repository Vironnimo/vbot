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

import stat
from contextlib import ExitStack, suppress
from dataclasses import replace
from pathlib import Path

from core.computers.ssh import SshOutcomeUnknown
from core.permissions import PermissionDenied
from core.sessions import SessionAddress
from core.tools._change_effects import (
    _MISMATCH_CODES,
    _STALE_FAILURE,
    ChangeBatch,
    _elsewhere,
    _error_data,
    _skipped_changes,
    _write_failure,
    cancelled_paths,
    change_batch,
    file_reports,
)
from core.tools._change_plan import (
    _UNREAD_CHANGES,
    _plan,
    _replacement_error,
    _staleness,
    _text,
    decode_text,
)
from core.tools._change_targets import (
    _current_path,
    _folder_problem,
    _move_destination_error,
    _same_entry,
)
from core.tools._edit_engine import with_literal_readings
from core.tools._line_diff import TextLineDiff
from core.tools._patch_entries import (
    _ABSENT,
    _observe_renamed,
    _rename_entry,
    _rename_source,
    _resolve,
    _Snapshot,
    _snapshot,
)
from core.tools._patch_report import _StepResult, interrupted_result
from core.tools._patch_syntax import _Operation, _PatchError
from core.tools._ssh_files import FileTarget, SshFile
from core.tools.change_tracker import ChangeTracker, uses_builtin_record_write
from core.tools.file_state import FileReadState, StaleReason, atomic_write_bytes, os_error_reason
from core.tools.tools import JsonObject, ToolContext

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
        rename = _rename_source(source, destination, before[source])
        if destination is not None and rename is not None:
            source = rename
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
            if adds and pending[source] != before[source]:
                guard_error = _replacement_error(
                    context, state, batch, source, before[source], _snapshot
                )
                if guard_error is not None:
                    outcome.fail(guard_error)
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


def _steps(operation: _Operation) -> list[_Operation]:
    """Split one patch operation into its steps: each hunk, then a move."""
    if operation.action != "update":
        return [operation]
    steps = [replace(operation, destination=None, hunks=[h]) for h in operation.hunks]
    if operation.destination:
        steps.append(_Operation("move", operation.path, operation.destination))
    return steps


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
    entries: dict[str, FileTarget] = {}
    resolution_errors: dict[str, JsonObject] = {}
    for operation in operations:
        for name in (operation.path, operation.destination):
            if name is not None and name not in resolved and name not in resolution_errors:
                try:
                    # Resolve the first use of the name. A Delete or Move can
                    # address even a cyclic link, and its target is not another
                    # file to change when checking parent/file overlaps.
                    # Update with Move to and no hunks is also just a Move.
                    entry_only = name != operation.path or not (
                        operation.action == "add" or operation.hunks
                    )
                    resolved[name] = _resolve(
                        context,
                        name,
                        access="write",
                        follow_final_link=not entry_only,
                        ssh=batch.ssh,
                    )
                    if entry_only:
                        entries[name] = resolved[name]
                    folder = _folder_problem(
                        name,
                        ssh=batch.ssh,
                        creating=operation.action == "add" or name == operation.destination,
                    )
                    if folder:
                        raise _PatchError("invalid_path", path=name, reason=folder)
                except _PatchError as error:
                    resolution_errors[name] = _error_data(error, batch)
    # A name first used for content can also have a later Delete or Move.
    for operation in operations:
        if operation.action in {"delete", "move"} or operation.destination:
            for name in (operation.path, operation.destination):
                if name is not None and name in resolved and name not in entries:
                    try:
                        entries[name] = _resolve(
                            context, name, access="write", follow_final_link=False, ssh=batch.ssh
                        )
                    except _PatchError as error:
                        resolution_errors[name] = _error_data(error, batch)
    all_paths = set(resolved.values()) | set(entries.values())
    # A later content change can reach a moved link's target under its new
    # name. Reserve its lock if possible. An unresolved target can only fail
    # that later change, whose fresh resolution must still be in all_paths.
    content_follows = False
    for operation in reversed(operations):
        if operation.action == "add" or operation.hunks:
            content_follows = True
        elif content_follows and operation.destination and operation.path in entries:
            with suppress(_PatchError):
                all_paths.add(_resolve(context, operation.path, access="write", ssh=batch.ssh))
    # A refused folder spelling is not also a request to create a file there.
    targets = {path for name, path in resolved.items() if name not in resolution_errors}
    targets.update(path for name, path in entries.items() if name not in resolution_errors)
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
                        entry = entries.get(name)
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


__all__ = [
    "ChangeBatch",
    "cancelled_paths",
    "change_batch",
    "decode_text",
    "file_reports",
    "run_operations",
]
