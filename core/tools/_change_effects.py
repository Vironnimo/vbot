"""Account for completed file changes, diagnose failures and report net effects."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from core.permissions import PermissionBoundary, PermissionDenied
from core.sessions import SessionAddress
from core.tools._change_plan import _UNREAD_CHANGES, _staleness, _text
from core.tools._line_diff import TextLineDiff
from core.tools._patch_entries import _ABSENT, _Snapshot
from core.tools._patch_report import _FileReport, _StepResult, file_report
from core.tools._patch_syntax import _EditRef, _Operation, _PatchError
from core.tools._path_suggestions import missing_file_message
from core.tools._ssh_files import FileTarget, SshFile, SshFiles
from core.tools._swarm_references import wiki_page_call
from core.tools._tool_context import uses_builtin_file_display
from core.tools.change_tracker import ChangeTracker
from core.tools.file_state import FileReadState, os_error_reason
from core.tools.tools import JsonObject, ToolContext
from core.utils.file_status import is_file_strict
from core.utils.paths import display_path

_WRITE_FAILED = "Could not change {path}: {reason}. Check this path before resending this change."
_WRITE_BUSY = (
    "Could not change {path}: {reason}. {path} is unchanged; send this change again after "
    "that program has finished, for example a running test or script."
)

_STALE_FAILURE = "{path} changed after this Session last read it; read it again before resending."

# Failures that mean the call's view of the file differs from its current content.
_MISMATCH_CODES = frozenset(
    {"text_not_found", "context_not_found", "ambiguous_match", "ambiguous_context"}
)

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
